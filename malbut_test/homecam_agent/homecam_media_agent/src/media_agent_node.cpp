#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <functional>
#include <future>
#include <limits>
#include <memory>
#include <mutex>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "homecam_media_agent/build_features.hpp"
#include "homecam_media_agent/config.hpp"
#include "homecam_media_agent/fall_settings_bridge.hpp"
#include "homecam_media_agent/heartbeat_client.hpp"
#include "homecam_media_agent/kvs_transport.hpp"
#include "homecam_media_agent/pipeline_builder.hpp"
#include "homecam_media_agent/session_client.hpp"
#include "malbut_interfaces/srv/control_web_talk.hpp"
#include "nav_msgs/msg/odometry.hpp"
#include "rclcpp/rclcpp.hpp"
#include "sensor_msgs/msg/camera_info.hpp"
#include "sensor_msgs/msg/image.hpp"
#include "std_msgs/msg/bool.hpp"
#include "std_msgs/msg/string.hpp"

#if HOMECAM_HAVE_GSTREAMER
#include <gst/app/gstappsrc.h>
#include <gst/app/gstappsink.h>
#include <gst/gst.h>
#endif

namespace homecam_media_agent
{

using namespace std::chrono_literals;
using WebTalkControl = malbut_interfaces::srv::ControlWebTalk;

namespace
{

// One web channel (2026-10-12): the resident robot_cloud_sync carries the
// heartbeat in its state upload. 10 s is the whole-request limit the HTTPS
// heartbeat had; a few answers may queue between the 250 ms collections.
constexpr char kHeartbeatRequestTopic[] = "/malbut/homecam/heartbeat/request";
constexpr char kHeartbeatReplyTopic[] = "/malbut/homecam/heartbeat/reply";
constexpr double kHeartbeatReplyTimeoutS = 10.0;
constexpr std::size_t kMaximumPendingHeartbeats = 4U;

struct QueuedEncodedFrame
{
  EncodedFrame frame;
  bool video{false};
  std::uint64_t generation{0U};
};

// A transport owns its own bounded sender queue and worker. The GStreamer
// appsink therefore never waits for KVS signaling/writeFrame on either path,
// and a stalled Storage session cannot reduce P2P frame delivery.
class TransportSender final
{
public:
  using Callback = std::function<void (QueuedEncodedFrame)>;

  explicit TransportSender(Callback callback)
  : callback_(std::move(callback)), worker_([this]() {run();})
  {
  }

  ~TransportSender()
  {
    stop();
  }

  TransportSender(const TransportSender &) = delete;
  TransportSender & operator=(const TransportSender &) = delete;

  bool enqueue(
    const EncodedFrame & frame, const bool video,
    const std::uint64_t generation)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (stopping_) {return false;}
    bool retained_all_frames = true;
    if (queue_.size() >= kMaximumQueuedFrames) {
      queue_.pop_front();
      retained_all_frames = false;
    }
    queue_.push_back(QueuedEncodedFrame{frame, video, generation});
    condition_.notify_one();
    return retained_all_frames;
  }

  void clear()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    queue_.clear();
  }

  void stop()
  {
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (stopping_) {return;}
      stopping_ = true;
      queue_.clear();
    }
    condition_.notify_all();
    if (worker_.joinable()) {worker_.join();}
  }

private:
  void run()
  {
    while (true) {
      QueuedEncodedFrame queued;
      {
        std::unique_lock<std::mutex> lock(mutex_);
        condition_.wait(lock, [this]() {return stopping_ || !queue_.empty();});
        if (stopping_) {return;}
        queued = std::move(queue_.front());
        queue_.pop_front();
      }
      try {
        callback_(std::move(queued));
      } catch (...) {
        // A transport adapter failure must not terminate the shared encoder
        // process or the other transport's sender worker.
      }
    }
  }

  static constexpr std::size_t kMaximumQueuedFrames = 256U;
  Callback callback_;
  std::mutex mutex_;
  std::condition_variable condition_;
  std::deque<QueuedEncodedFrame> queue_;
  bool stopping_{false};
  std::thread worker_;
};

// How the guardian's voice is played (2026-10-13, compared by ear on the robot).
enum class PttPlayout { kScheduled, kArrival, kBuffered, kAdaptive };

bool parse_ptt_playout(const std::string & name, PttPlayout * mode)
{
  if (name == "scheduled") {
    *mode = PttPlayout::kScheduled;
  } else if (name == "arrival") {
    *mode = PttPlayout::kArrival;
  } else if (name == "buffered") {
    *mode = PttPlayout::kBuffered;
  } else if (name == "adaptive") {
    *mode = PttPlayout::kAdaptive;
  } else {
    return false;
  }
  return true;
}

const char * ptt_playout_name(const PttPlayout mode)
{
  return mode == PttPlayout::kScheduled ? "scheduled" :
         mode == PttPlayout::kArrival ? "arrival" :
         mode == PttPlayout::kBuffered ? "buffered" : "adaptive";
}

// What one voice frame went through, for the 5 s diagnostic line.
struct PttFrameNote
{
  bool dropped{false};
  bool skipped{false};
  bool reanchored{false};
  bool concealed{false};
  std::int64_t late_ns{0};
  std::int64_t delay_ns{-1};
  std::int64_t target_ns{-1};
};

}  // namespace

class MediaAgentNode final : public rclcpp::Node
{
public:
  MediaAgentNode()
  : Node("homecam_media_agent")
  {
    declare_parameters();
    config_ = read_config();
    const auto errors = validate_config(config_);
    if (!errors.empty()) {
      std::string combined;
      for (const auto & error : errors) {
        combined += (combined.empty() ? "" : "; ") + error;
      }
      throw std::invalid_argument("invalid homecam media configuration: " + combined);
    }
    media_permitted_.store(config_.camera_enabled);
    // How the guardian's voice is played (2026-10-13, compared by ear on the
    // robot): "arrival" as it comes (as before 2026-10-09), "scheduled" on the
    // sender's timeline (2026-10-09, it broke up), "buffered" on the sender's
    // timeline behind a jitter buffer of ptt_playout_delay_ms, "adaptive" behind
    // a jitter buffer that follows the network. Both switch with ros2 param set;
    // the next voice frame uses them. Default adaptive since 2026-10-14: no
    // break-up on the robot, about 1 s behind.
    PttPlayout initial_mode = PttPlayout::kAdaptive;
    if (!parse_ptt_playout(get_parameter("ptt_playout_mode").as_string(), &initial_mode)) {
      throw std::invalid_argument(
              "ptt_playout_mode must be arrival, scheduled, buffered or adaptive");
    }
    ptt_mode_.store(initial_mode);
    ptt_plc_.store(get_parameter("ptt_plc").as_bool());
    ptt_fec_.store(get_parameter("ptt_fec").as_bool());
    const auto initial_delay_ms = get_parameter("ptt_playout_delay_ms").as_int();
    if (initial_delay_ms < 100 || initial_delay_ms > 1000) {
      throw std::invalid_argument("ptt_playout_delay_ms must be within 100-1000");
    }
    ptt_delay_ns_.store(initial_delay_ms * 1'000'000);
    ptt_mode_callback_ = add_on_set_parameters_callback(
      [this](const std::vector<rclcpp::Parameter> & parameters) {
        rcl_interfaces::msg::SetParametersResult result;
        result.successful = true;
        for (const auto & parameter : parameters) {
          if (parameter.get_name() == "ptt_playout_mode") {
            PttPlayout mode = PttPlayout::kArrival;
            if (!parse_ptt_playout(parameter.as_string(), &mode)) {
              result.successful = false;
              result.reason =
                "ptt_playout_mode must be arrival, scheduled, buffered or adaptive";
              return result;
            }
            ptt_mode_.store(mode);
            RCLCPP_INFO(get_logger(), "PTT playout mode: %s", ptt_playout_name(mode));
          } else if (parameter.get_name() == "ptt_playout_delay_ms") {
            const auto delay_ms = parameter.as_int();
            if (delay_ms < 100 || delay_ms > 1000) {
              result.successful = false;
              result.reason = "ptt_playout_delay_ms must be within 100-1000";
              return result;
            }
            ptt_delay_ns_.store(delay_ms * 1'000'000);
            RCLCPP_INFO(get_logger(), "PTT playout delay: %ld ms", static_cast<long>(delay_ms));
          } else if (parameter.get_name() == "ptt_plc") {
            ptt_plc_.store(parameter.as_bool());
            RCLCPP_INFO(get_logger(), "PTT concealment (PLC): %s",
              parameter.as_bool() ? "on" : "off");
          } else if (parameter.get_name() == "ptt_fec") {
            ptt_fec_.store(parameter.as_bool());
            RCLCPP_INFO(get_logger(), "PTT Opus FEC: %s", parameter.as_bool() ? "on" : "off");
          }
        }
        return result;
      });

    const char * const token_file = std::getenv("HOMECAM_DEVICE_TOKEN_FILE");
    const char * const environment_token = std::getenv("HOMECAM_DEVICE_TOKEN");
    const std::string token = load_device_token(
      token_file == nullptr ? "" : token_file,
      environment_token == nullptr ? "" : environment_token);
    // One web channel (2026-10-12): robot_cloud_sync carries the heartbeat in its
    // state upload. Configured as before: a valid backend URL and device token.
    heartbeat_relay_enabled_ =
      is_allowed_backend_url(trim_trailing_slashes(config_.backend_url)) &&
      is_valid_device_token(token);
    if (heartbeat_relay_enabled_) {
      heartbeat_requests_ = create_publisher<std_msgs::msg::String>(
        kHeartbeatRequestTopic, rclcpp::QoS(10).reliable());
      heartbeat_replies_ = create_subscription<std_msgs::msg::String>(
        kHeartbeatReplyTopic, rclcpp::QoS(10).reliable(),
        [this](const std_msgs::msg::String::ConstSharedPtr message) {
          receive_heartbeat_reply(message->data);
        });
    }
    last_heartbeat_reply_at_ = steady_now_ns() / 1e9;
    session_client_ = std::make_unique<DeviceSessionClient>(
      trim_trailing_slashes(config_.backend_url), config_.device_id, token);
    desired_state_confirmed_ = config_.backend_url.empty();
    web_talk_client_ = create_client<WebTalkControl>("/malbut/speech/web_talk_control");
    rcl_interfaces::msg::ParameterDescriptor readonly;
    readonly.read_only = true;
    const auto bridge_id = declare_parameter<std::string>("fall_bridge_runtime_id", "", readonly);
    const auto manager_id = declare_parameter<std::string>("fall_manager_runtime_id", "", readonly);
    const auto vlm_id = declare_parameter<std::string>("fall_vlm_runtime_id", "", readonly);
    if (!bridge_id.empty() || !manager_id.empty() || !vlm_id.empty()) {
      fall_bridge_ = std::make_unique<FallSettingsBridge>(
        bridge_id, manager_id, vlm_id, steady_now_ns() / 1e9);
      const auto qos = rclcpp::QoS(1).reliable().transient_local();
      fall_snapshots_ = create_publisher<FallSettingsBridge::Snapshot>(
        "/malbut/falls/settings/snapshot", qos);
      fall_reports_ = create_subscription<FallSettingsBridge::Report>(
        "/malbut/falls/settings/report", qos,
        [this](const FallSettingsBridge::Report::ConstSharedPtr report) {
          if (fall_bridge_->accept_report(*report, steady_now_ns() / 1e9)) {
            publish_heartbeat();
          }
        });
      fall_snapshots_->publish(fall_bridge_->snapshot());
    }
    transport_ = make_kvs_transport();
    storage_transport_ = make_kvs_transport();
#if HOMECAM_HAVE_GSTREAMER
    p2p_sender_ = std::make_unique<TransportSender>(
      [this](QueuedEncodedFrame queued) {
        send_queued_frame(std::move(queued), false);
      });
    storage_sender_ = std::make_unique<TransportSender>(
      [this](QueuedEncodedFrame queued) {
        send_queued_frame(std::move(queued), true);
      });
#endif
    transport_->set_ptt_audio_callback(
      [this](const EncodedFrame & frame) {
        if (
          shutting_down_.load() ||
          !media_generation_allows_io(
            active_transport_generation_.load(),
            session_generation_.load(),
            media_permitted_.load()))
        {
          return;
        }
#if HOMECAM_HAVE_GSTREAMER
        push_ptt_audio(frame);
#else
        (void)frame;
#endif
      });

    image_subscription_ = create_subscription<sensor_msgs::msg::Image>(
      config_.image_topic, rclcpp::SensorDataQoS(),
      [this](sensor_msgs::msg::Image::ConstSharedPtr message) {
        if (std::chrono::steady_clock::now() >= demo_until_) {
          on_image(message);
        }
      });
    demo_subscription_ = create_subscription<sensor_msgs::msg::Image>(
      "/malbut/demo/image", rclcpp::SensorDataQoS(),
      [this](sensor_msgs::msg::Image::ConstSharedPtr message) {
        demo_until_ = std::chrono::steady_clock::now() + std::chrono::seconds(1);
        on_image(message);
      });

    if (!config_.camera_info_topic.empty()) {
      camera_info_subscription_ = create_subscription<sensor_msgs::msg::CameraInfo>(
        config_.camera_info_topic, rclcpp::SensorDataQoS(),
        [this](sensor_msgs::msg::CameraInfo::ConstSharedPtr) {
          camera_info_received_.store(true);
        });
    }
    if (!config_.odom_topic.empty()) {
      odom_subscription_ = create_subscription<nav_msgs::msg::Odometry>(
        config_.odom_topic, rclcpp::SensorDataQoS(),
        [this](nav_msgs::msg::Odometry::ConstSharedPtr) {
          odom_received_.store(true);
        });
    }
    monitoring_publisher_ = create_publisher<std_msgs::msg::Bool>(
      "/homecam/monitoring_enabled",
      rclcpp::QoS(1).reliable().transient_local());
    storage_session_publisher_ = create_publisher<std_msgs::msg::String>(
      "/homecam/storage_session_id",
      rclcpp::QoS(1).reliable().transient_local());
    publish_monitoring_state();
    publish_storage_session_id();

    heartbeat_timer_ = create_wall_timer(
      std::chrono::milliseconds(config_.heartbeat_interval_ms),
      std::bind(&MediaAgentNode::publish_heartbeat, this));

#if HOMECAM_HAVE_GSTREAMER
    gst_init(nullptr, nullptr);
    start_audio_capture();
    RCLCPP_INFO(
      get_logger(),
      "GStreamer ready; video encoding starts when a viewer or storage peer connects");
#else
    RCLCPP_WARN(
      get_logger(),
      "GStreamer development libraries were absent at build time; "
      "running image-health tracking only");
#endif
    session_timer_ = create_wall_timer(
      250ms, std::bind(&MediaAgentNode::maintain_media_runtime, this));

#if HOMECAM_HAVE_KVS && HOMECAM_HAVE_GSTREAMER
    RCLCPP_INFO(
      get_logger(),
      "Amazon KVS WebRTC transport is enabled; the device session will start "
      "after the backend issues short-lived credentials.");
#elif HOMECAM_HAVE_KVS
    RCLCPP_WARN(
      get_logger(),
      "Amazon KVS WebRTC transport is enabled, but GStreamer is unavailable; "
      "no device media session will be opened.");
#elif HOMECAM_HAVE_GSTREAMER
    RCLCPP_WARN(
      get_logger(),
      "Amazon KVS WebRTC SDK support is disabled. Video encoding stays idle unless "
      "encode_without_consumer is enabled for local diagnostics.");
#else
    RCLCPP_WARN(
      get_logger(),
      "Remote media is disabled and GStreamer is unavailable; camera frames "
      "are health-checked but are not encoded or sent.");
#endif
    RCLCPP_INFO(get_logger(), "%s", transport_->status().c_str());
    RCLCPP_INFO(
      get_logger(), "Storage transport: %s",
      storage_transport_->status().c_str());

    if (!heartbeat_relay_enabled_) {
      RCLCPP_WARN(
        get_logger(),
        "Remote heartbeat disabled. Configure backend_url and the "
        "HOMECAM_DEVICE_TOKEN_FILE credential.");
    }

    RCLCPP_INFO(
      get_logger(),
      "Listening for camera frames on %s (no velocity command publisher is created)",
      config_.image_topic.c_str());
  }

  ~MediaAgentNode() override
  {
    shutting_down_.store(true);
    media_permitted_.store(false);
    session_generation_.fetch_add(1U);
    active_transport_generation_.store(0U);
    if (session_future_.valid()) {
      session_future_.wait();
      collect_session_result();
    }
    if (storage_session_future_.valid()) {
      storage_session_future_.wait();
      collect_storage_session_result();
    }
#if HOMECAM_HAVE_GSTREAMER
    p2p_sender_->stop();
    storage_sender_->stop();
#endif
    {
      std::lock_guard<std::mutex> lock(transport_mutex_);
      transport_->set_ptt_audio_callback({});
      transport_->stop();
    }
    {
      std::lock_guard<std::mutex> lock(storage_transport_mutex_);
      storage_transport_->stop();
    }
    const std::string session_to_close =
      !cleanup_session_id_.empty() ?
      cleanup_session_id_ : active_session_id_;
    if (session_client_->available() &&
      is_valid_session_id(session_to_close))
    {
      const SessionCloseResult result =
        session_client_->close(session_to_close);
      if (!result.terminal()) {
        RCLCPP_WARN(
          get_logger(), "Could not close backend device session: %s",
          result.error.c_str());
      }
    }
    if (session_client_->available() &&
      is_valid_session_id(storage_session_id_))
    {
      const SessionCloseResult result =
        session_client_->close(storage_session_id_);
      if (!result.terminal()) {
        RCLCPP_WARN(
          get_logger(), "Could not close backend storage session: %s",
          result.error.c_str());
      }
    }
#if HOMECAM_HAVE_GSTREAMER
    stop_pipeline();
    stop_audio_capture();
    stop_ptt_playback();
#endif
  }

private:
  void declare_parameters()
  {
    declare_parameter<std::string>("image_topic", "/depth_cam/depth_cam");
    declare_parameter<std::string>(
      "camera_info_topic", "/depth_cam/rgb/camera_info");
    declare_parameter<std::string>("odom_topic", "/odom");
    declare_parameter<std::string>("audio_source", "default");
    declare_parameter<std::string>("audio_sink", "default");
    declare_parameter<std::string>("encoder", "x264");
    declare_parameter<std::string>("device_id", "");
    declare_parameter<std::string>("backend_url", "");
    declare_parameter<std::string>("source_profile", "unknown");
    declare_parameter<int>("fps", 15);
    declare_parameter<int>("bitrate_kbps", 700);
    declare_parameter<int>("heartbeat_interval_ms", 1000);
    declare_parameter<int>("frame_timeout_ms", 2000);
    declare_parameter<bool>("monitoring_enabled", false);
    declare_parameter<bool>("camera_enabled", true);
    declare_parameter<bool>("microphone_enabled", true);
    declare_parameter<bool>("encode_without_consumer", false);
    declare_parameter<std::string>("ptt_playout_mode", "adaptive");
    declare_parameter<int>("ptt_playout_delay_ms", 300);
    declare_parameter<bool>("ptt_plc", true);
    declare_parameter<bool>("ptt_fec", false);
  }

  MediaConfig read_config() const
  {
    MediaConfig config;
    config.image_topic = get_parameter("image_topic").as_string();
    config.camera_info_topic = get_parameter("camera_info_topic").as_string();
    config.odom_topic = get_parameter("odom_topic").as_string();
    config.audio_source = get_parameter("audio_source").as_string();
    config.audio_sink = get_parameter("audio_sink").as_string();
    config.encoder = get_parameter("encoder").as_string();
    config.device_id = get_parameter("device_id").as_string();
    config.backend_url = get_parameter("backend_url").as_string();
    config.source_profile = get_parameter("source_profile").as_string();
    config.fps = static_cast<int>(get_parameter("fps").as_int());
    config.bitrate_kbps = static_cast<int>(get_parameter("bitrate_kbps").as_int());
    config.heartbeat_interval_ms =
      static_cast<int>(get_parameter("heartbeat_interval_ms").as_int());
    config.frame_timeout_ms =
      static_cast<int>(get_parameter("frame_timeout_ms").as_int());
    config.monitoring_enabled = get_parameter("monitoring_enabled").as_bool();
    config.camera_enabled = get_parameter("camera_enabled").as_bool();
    config.microphone_enabled = get_parameter("microphone_enabled").as_bool();
    config.encode_without_consumer = get_parameter("encode_without_consumer").as_bool();
    return config;
  }

  void on_image(const sensor_msgs::msg::Image::ConstSharedPtr message)
  {
    frames_received_.fetch_add(1);
    last_frame_time_ = std::chrono::steady_clock::now();
    has_frame_.store(true);

    if (!config_.camera_enabled || !video_demand_) {
      return;
    }

#if HOMECAM_HAVE_GSTREAMER
    const bool dimensions_fit =
      message->width <= static_cast<std::uint32_t>(
      std::numeric_limits<int>::max()) &&
      message->height <= static_cast<std::uint32_t>(
      std::numeric_limits<int>::max());
    if (
      pipeline_ != nullptr &&
      (!dimensions_fit ||
      !video_format_matches(
        format_, message->encoding, static_cast<int>(message->width),
        static_cast<int>(message->height))))
    {
      RCLCPP_WARN(
        get_logger(),
        "Camera format changed from %dx%d %s to %ux%u %s; "
        "restarting the video pipeline",
        format_.width, format_.height, format_.ros_encoding.c_str(),
        message->width, message->height, message->encoding.c_str());
      stop_pipeline();
    }
    if (pipeline_ == nullptr &&
      std::chrono::steady_clock::now() < next_video_retry_)
    {
      return;
    }
    if (pipeline_ == nullptr) {
      if (!start_pipeline(*message)) {
        return;
      }
    }
    push_image(*message);
#else
    (void)message;
#endif
  }

#if HOMECAM_HAVE_GSTREAMER
  bool start_pipeline(const sensor_msgs::msg::Image & message)
  {
    try {
      if (
        message.width > static_cast<std::uint32_t>(
          std::numeric_limits<int>::max()) ||
        message.height > static_cast<std::uint32_t>(
          std::numeric_limits<int>::max()))
      {
        throw std::invalid_argument("video dimensions exceed the supported range");
      }
      format_ = video_format_from_ros(
        message.encoding, static_cast<int>(message.width),
        static_cast<int>(message.height));
      constexpr bool use_fake_sink = HOMECAM_HAVE_KVS == 0;
      const std::string description =
        build_video_pipeline(config_, format_, use_fake_sink);
      GError * error = nullptr;
      pipeline_ = gst_parse_launch(description.c_str(), &error);
      if (pipeline_ == nullptr || error != nullptr) {
        const std::string detail =
          error == nullptr ? "unknown GStreamer parse error" : error->message;
        if (error != nullptr) {
          g_error_free(error);
        }
        RCLCPP_ERROR(get_logger(), "Cannot create video pipeline: %s", detail.c_str());
        stop_pipeline();
        schedule_video_retry();
        return false;
      }
      video_source_ = gst_bin_get_by_name(GST_BIN(pipeline_), "ros_video_source");
      if (video_source_ == nullptr) {
        RCLCPP_ERROR(get_logger(), "Video pipeline has no ros_video_source appsrc");
        stop_pipeline();
        schedule_video_retry();
        return false;
      }
#if HOMECAM_HAVE_KVS
      video_encoded_sink_ =
        gst_bin_get_by_name(GST_BIN(pipeline_), "kvs_video_sink");
      if (video_encoded_sink_ == nullptr) {
        RCLCPP_ERROR(get_logger(), "Video pipeline has no kvs_video_sink appsink");
        stop_pipeline();
        schedule_video_retry();
        return false;
      }
      g_signal_connect(
        video_encoded_sink_, "new-sample",
        G_CALLBACK(MediaAgentNode::on_video_sample), this);
#endif
      const auto state = gst_element_set_state(pipeline_, GST_STATE_PLAYING);
      if (state == GST_STATE_CHANGE_FAILURE) {
        RCLCPP_ERROR(get_logger(), "GStreamer video pipeline failed to start");
        stop_pipeline();
        schedule_video_retry();
        return false;
      }
      RCLCPP_INFO(
        get_logger(), "Video encoder started: %dx%d %s -> H.264, %d FPS, %d kbps",
        format_.width, format_.height, format_.gst_format.c_str(),
        config_.fps, config_.bitrate_kbps);
      return true;
    } catch (const std::exception & exception) {
      RCLCPP_ERROR(get_logger(), "Cannot configure video pipeline: %s", exception.what());
      schedule_video_retry();
      return false;
    }
  }

  void push_image(const sensor_msgs::msg::Image & message)
  {
    const std::size_t packed_row =
      static_cast<std::size_t>(message.width) * format_.bytes_per_pixel;
    const std::size_t packed_size =
      packed_row * static_cast<std::size_t>(message.height);
    const std::size_t required_size =
      static_cast<std::size_t>(message.step) *
      static_cast<std::size_t>(message.height);
    if (message.step < packed_row || message.data.size() < required_size) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 5000,
        "Dropping malformed image: step=%u, data=%zu, expected at least %zu",
        message.step, message.data.size(), required_size);
      return;
    }

    GstBuffer * buffer = gst_buffer_new_allocate(nullptr, packed_size, nullptr);
    if (buffer == nullptr) {
      RCLCPP_ERROR_THROTTLE(
        get_logger(), *get_clock(), 5000, "Cannot allocate GStreamer frame buffer");
      return;
    }

    GstMapInfo map;
    if (!gst_buffer_map(buffer, &map, GST_MAP_WRITE)) {
      gst_buffer_unref(buffer);
      RCLCPP_ERROR_THROTTLE(
        get_logger(), *get_clock(), 5000, "Cannot map GStreamer frame buffer");
      return;
    }
    for (std::size_t row = 0; row < message.height; ++row) {
      std::memcpy(
        map.data + row * packed_row,
        message.data.data() + row * static_cast<std::size_t>(message.step),
        packed_row);
    }
    gst_buffer_unmap(buffer, &map);

    const auto flow = gst_app_src_push_buffer(GST_APP_SRC(video_source_), buffer);
    if (flow != GST_FLOW_OK) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 5000,
        "GStreamer rejected a camera frame (flow=%d)", static_cast<int>(flow));
    }
  }

  static GstFlowReturn on_video_sample(GstAppSink * sink, gpointer user_data)
  {
    return static_cast<MediaAgentNode *>(user_data)->forward_encoded_sample(
      sink, true);
  }

  static GstFlowReturn on_audio_sample(GstAppSink * sink, gpointer user_data)
  {
    return static_cast<MediaAgentNode *>(user_data)->forward_encoded_sample(
      sink, false);
  }

  GstFlowReturn forward_encoded_sample(GstAppSink * sink, const bool is_video)
  {
    GstSample * sample = gst_app_sink_pull_sample(sink);
    if (sample == nullptr) {
      return GST_FLOW_EOS;
    }
    GstBuffer * buffer = gst_sample_get_buffer(sample);
    GstMapInfo map;
    if (buffer == nullptr || !gst_buffer_map(buffer, &map, GST_MAP_READ)) {
      gst_sample_unref(sample);
      return GST_FLOW_ERROR;
    }

    EncodedFrame frame;
    frame.payload.assign(map.data, map.data + map.size);
    std::int64_t pipeline_timestamp_ns = -1;
    if (GST_BUFFER_PTS_IS_VALID(buffer)) {
      pipeline_timestamp_ns =
        GST_BUFFER_PTS(buffer) >
        static_cast<GstClockTime>(std::numeric_limits<std::int64_t>::max()) ?
        std::numeric_limits<std::int64_t>::max() :
        static_cast<std::int64_t>(GST_BUFFER_PTS(buffer));
    }
    frame.presentation_time_ns = is_video ?
      media_timeline_.stamp(pipeline_timestamp_ns, steady_now_ns()) :
      audio_timeline_.stamp(pipeline_timestamp_ns, steady_now_ns());
    frame.key_frame =
      !GST_BUFFER_FLAG_IS_SET(buffer, GST_BUFFER_FLAG_DELTA_UNIT);
    gst_buffer_unmap(buffer, &map);
    gst_sample_unref(sample);

    if (shutting_down_.load()) {
      return GST_FLOW_FLUSHING;
    }
    const bool p2p_allowed = media_generation_allows_io(
      active_transport_generation_.load(),
      session_generation_.load(), media_permitted_.load());
    const bool storage_allowed = media_generation_allows_io(
      storage_transport_generation_.load(),
      storage_generation_.load(), media_permitted_.load());
    if (!p2p_allowed && !storage_allowed) {
      return GST_FLOW_OK;
    }
    if (
      p2p_allowed &&
      !p2p_sender_->enqueue(frame, is_video, session_generation_.load()))
    {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "P2P sender queue is saturated; dropping its oldest encoded frame");
    }
    if (
      storage_allowed &&
      !storage_sender_->enqueue(frame, is_video, storage_generation_.load()))
    {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "Storage sender queue is saturated; dropping its oldest encoded frame");
    }
    return GST_FLOW_OK;
  }

  void send_queued_frame(QueuedEncodedFrame queued, const bool storage)
  {
    if (shutting_down_.load()) {return;}
    const auto is_frame_allowed = [&]() {
      if (storage) {
        return queued.generation == storage_generation_.load() &&
               media_generation_allows_io(
                 storage_transport_generation_.load(), queued.generation,
                 media_permitted_.load());
      }
      return queued.generation == session_generation_.load() &&
             media_generation_allows_io(
               active_transport_generation_.load(), queued.generation,
               media_permitted_.load());
    };
    if (!is_frame_allowed()) {return;}

    KvsTransport * const target =
      storage ? storage_transport_.get() : transport_.get();
    std::mutex & target_mutex =
      storage ? storage_transport_mutex_ : transport_mutex_;
    std::string error;
    bool accepted = false;
    {
      std::lock_guard<std::mutex> lock(target_mutex);
      if (shutting_down_.load()) {return;}
      if (!is_frame_allowed()) {return;}
      accepted = queued.video ?
        target->push_h264(queued.frame, &error) :
        target->push_opus(queued.frame, &error);
    }
    if (accepted) {return;}
    const char * const label = storage ? "storage" : "P2P";
    if (
      error == "KVS signaling is ready but no peer is connected" ||
      error == "KVS peer exists but SRTP is not ready")
    {
      RCLCPP_DEBUG_THROTTLE(
        get_logger(), *get_clock(), 30000,
        "Encoded %s is waiting for the %s peer: %s",
        queued.video ? "H.264" : "Opus", label, error.c_str());
    } else {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "Encoded %s was not accepted by the %s transport: %s",
        queued.video ? "H.264" : "Opus", label, error.c_str());
    }
  }

  bool start_audio_capture()
  {
    stop_audio_capture();
    constexpr bool use_fake_sink = HOMECAM_HAVE_KVS == 0;
    const std::string description = build_audio_capture_pipeline(
      config_, !config_.microphone_enabled, use_fake_sink);
    GError * error = nullptr;
    audio_capture_pipeline_ = gst_parse_launch(description.c_str(), &error);
    if (audio_capture_pipeline_ == nullptr || error != nullptr) {
      const std::string detail =
        error == nullptr ? "unknown GStreamer parse error" : error->message;
      if (error != nullptr) {
        g_error_free(error);
      }
      RCLCPP_ERROR(
        get_logger(), "Cannot create audio capture pipeline: %s", detail.c_str());
      stop_audio_capture();
      schedule_audio_retry();
      return false;
    }
#if HOMECAM_HAVE_KVS
    audio_encoded_sink_ =
      gst_bin_get_by_name(GST_BIN(audio_capture_pipeline_), "kvs_audio_sink");
    if (audio_encoded_sink_ == nullptr) {
      RCLCPP_ERROR(get_logger(), "Audio pipeline has no kvs_audio_sink appsink");
      stop_audio_capture();
      schedule_audio_retry();
      return false;
    }
    g_signal_connect(
      audio_encoded_sink_, "new-sample",
      G_CALLBACK(MediaAgentNode::on_audio_sample), this);
#endif
    const auto state =
      gst_element_set_state(audio_capture_pipeline_, GST_STATE_PLAYING);
    if (state == GST_STATE_CHANGE_FAILURE) {
      RCLCPP_ERROR(get_logger(), "GStreamer audio capture pipeline failed to start");
      stop_audio_capture();
      schedule_audio_retry();
      return false;
    }
    RCLCPP_INFO(
      get_logger(), "Audio capture started with %s Opus source",
      config_.microphone_enabled ? config_.audio_source.c_str() : "silent");
    return true;
  }

  void stop_audio_capture()
  {
#if HOMECAM_HAVE_KVS
    if (audio_encoded_sink_ != nullptr) {
      gst_object_unref(audio_encoded_sink_);
      audio_encoded_sink_ = nullptr;
    }
#endif
    if (audio_capture_pipeline_ != nullptr) {
      gst_element_set_state(audio_capture_pipeline_, GST_STATE_NULL);
      gst_object_unref(audio_capture_pipeline_);
      audio_capture_pipeline_ = nullptr;
    }
  }

  void push_ptt_audio(const EncodedFrame & frame)
  {
    std::lock_guard<std::mutex> lock(ptt_mutex_);
    if (shutting_down_.load() || steady_now_ns() >= ptt_allowed_until_ns_.load()) {
      return;
    }
    if (ptt_playback_pipeline_ != nullptr &&
      !pipeline_bus_healthy(ptt_playback_pipeline_, "PTT playback"))
    {
      stop_ptt_playback_locked();
      next_ptt_retry_ = std::chrono::steady_clock::now() + 3s;
    }
    if (ptt_source_ != nullptr &&
      (ptt_pipeline_mode_ != ptt_mode_.load() || ptt_pipeline_plc_ != ptt_plc_.load() ||
      ptt_pipeline_fec_ != ptt_fec_.load()))
    {
      stop_ptt_playback_locked();  // A playout setting changed: rebuild for it now.
    }
    if (ptt_source_ == nullptr &&
      std::chrono::steady_clock::now() < next_ptt_retry_)
    {
      return;
    }
    if (ptt_source_ == nullptr && !start_ptt_playback_locked()) {
      return;
    }
    const std::int64_t frame_ns = std::max<std::int64_t>(frame.presentation_time_ns, 0);
    // Arrival plays frames as they come (sync=false); the PTS only orders them.
    std::int64_t playout_ns = frame_ns;
    std::int64_t conceal_from_ns = -1;
    PttFrameNote note;
    if (ptt_pipeline_mode_ == PttPlayout::kScheduled) {
      playout_ns = ptt_schedule_.schedule(frame_ns, ptt_running_time_locked());
    } else if (ptt_pipeline_mode_ == PttPlayout::kBuffered) {
      ptt_buffer_.set_delay(ptt_delay_ns_.load());
      const auto plan = ptt_buffer_.schedule(frame_ns, ptt_running_time_locked());
      // Too late for its slot: a 20 ms hole rather than moving everything.
      playout_ns = plan.playout_ns;
      note.dropped = plan.dropped;
      note.reanchored = plan.reanchored;
      note.late_ns = plan.late_ns;
      note.delay_ns = ptt_buffer_.delay_ns();
    } else if (ptt_pipeline_mode_ == PttPlayout::kAdaptive) {
      const auto plan = ptt_adaptive_.schedule(
        frame_ns, ptt_running_time_locked(), frame.payload.size());
      playout_ns = plan.playout_ns;
      note.dropped = plan.dropped;
      note.skipped = plan.skipped;
      note.reanchored = plan.reanchored;
      note.late_ns = plan.late_ns;
      note.delay_ns = plan.delay_ns;
      note.target_ns = plan.target_ns;
      if (ptt_pipeline_plc_ && plan.gap_start_ns >= 0 && playout_ns > plan.gap_start_ns) {
        conceal_from_ns = plan.gap_start_ns;  // Frames lost on the way: let opusdec fill in.
        note.concealed = true;
      }
    }
    note_ptt_frame_locked(note);
    if (playout_ns < 0) {
      return;
    }
    GstBuffer * buffer =
      gst_buffer_new_allocate(nullptr, frame.payload.size(), nullptr);
    if (buffer == nullptr) {
      return;
    }
    gst_buffer_fill(buffer, 0, frame.payload.data(), frame.payload.size());
    GST_BUFFER_PTS(buffer) = static_cast<GstClockTime>(playout_ns);
    // Device startup/allocation may outlast the permission checked on entry.
    if (shutting_down_.load() || steady_now_ns() >= ptt_allowed_until_ns_.load()) {
      gst_buffer_unref(buffer);
      stop_ptt_playback_locked();
      return;
    }
    if (conceal_from_ns >= 0) {
      send_ptt_gap_locked(conceal_from_ns, playout_ns - conceal_from_ns);
    }
    const auto flow = gst_app_src_push_buffer(GST_APP_SRC(ptt_source_), buffer);
    if (flow != GST_FLOW_OK) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 5000,
        "PTT playback rejected Opus frame (flow=%d)", static_cast<int>(flow));
    }
  }

  // Every 5 s of talk, one line on how the voice arrived and was played
  // (2026-10-13): if it breaks up again, this tells why.
  void note_ptt_frame_locked(const PttFrameNote & note)
  {
    const std::int64_t now = steady_now_ns();
    PttStats & stats = ptt_stats_;
    if (stats.window_start_ns == 0) {
      stats.window_start_ns = now;
    }
    if (stats.last_arrival_ns != 0) {
      stats.max_gap_ns = std::max(stats.max_gap_ns, now - stats.last_arrival_ns);
    }
    stats.last_arrival_ns = now;
    ++stats.frames;
    stats.dropped_late += note.dropped ? 1 : 0;
    stats.skipped += note.skipped ? 1 : 0;
    stats.reanchored += note.reanchored ? 1 : 0;
    stats.concealed += note.concealed ? 1 : 0;
    stats.max_late_ns = std::max(stats.max_late_ns, note.late_ns);
    if (note.delay_ns >= 0) {
      stats.delay_ns = note.delay_ns;
    }
    if (note.target_ns >= 0) {
      stats.target_ns = note.target_ns;
    }
    if (now - stats.window_start_ns >= 5'000'000'000) {
      RCLCPP_INFO(
        get_logger(),
        "PTT 5s: mode=%s plc=%s fec=%s delay=%ldms target=%ldms frames=%d "
        "dropped_late=%d skipped=%d reanchored=%d concealed=%d max_late=%ldms max_gap=%ldms",
        ptt_playout_name(ptt_pipeline_mode_), ptt_pipeline_plc_ ? "on" : "off",
        ptt_pipeline_fec_ ? "on" : "off", static_cast<long>(stats.delay_ns / 1'000'000),
        static_cast<long>(stats.target_ns / 1'000'000), stats.frames, stats.dropped_late,
        stats.skipped, stats.reanchored, stats.concealed,
        static_cast<long>(stats.max_late_ns / 1'000'000),
        static_cast<long>(stats.max_gap_ns / 1'000'000));
      stats = PttStats{};
      stats.window_start_ns = stats.last_arrival_ns = now;
    }
  }

  // Report a hole ahead of the next frame so opusdec conceals it (PLC/FEC).
  void send_ptt_gap_locked(const std::int64_t start_ns, const std::int64_t duration_ns)
  {
    gst_element_send_event(
      ptt_source_, gst_event_new_gap(
        static_cast<GstClockTime>(start_ns), static_cast<GstClockTime>(duration_ns)));
  }

  // The playback pipeline's running time; zero until its clock starts.
  std::int64_t ptt_running_time_locked() const
  {
    GstClock * const clock = gst_element_get_clock(ptt_playback_pipeline_);
    if (clock == nullptr) {
      return 0;
    }
    const GstClockTime now = gst_clock_get_time(clock);
    gst_object_unref(clock);
    const GstClockTime base = gst_element_get_base_time(ptt_playback_pipeline_);
    return now > base ? static_cast<std::int64_t>(now - base) : 0;
  }

  bool start_ptt_playback_locked()
  {
    ptt_schedule_.reset();
    ptt_buffer_.reset();
    ptt_adaptive_.reset();
    ptt_stats_ = PttStats{};
    ptt_pipeline_mode_ = ptt_mode_.load();
    ptt_pipeline_plc_ = ptt_plc_.load();
    ptt_pipeline_fec_ = ptt_fec_.load();
    PttPipelineOptions options;
    options.scheduled = ptt_pipeline_mode_ != PttPlayout::kArrival;
    // As it arrives keeps the pipeline before 2026-10-09; FEC can still be tried.
    options.plc = options.scheduled && ptt_pipeline_plc_;
    options.fec = ptt_pipeline_fec_;
    options.queue_ns =
      ptt_pipeline_mode_ == PttPlayout::kArrival ? 200'000'000 :
      ptt_pipeline_mode_ == PttPlayout::kScheduled ? 500'000'000 : 1'500'000'000;
    const std::string description = build_ptt_playback_pipeline(config_, options);
    GError * error = nullptr;
    ptt_playback_pipeline_ = gst_parse_launch(description.c_str(), &error);
    if (ptt_playback_pipeline_ == nullptr || error != nullptr) {
      const std::string detail =
        error == nullptr ? "unknown GStreamer parse error" : error->message;
      if (error != nullptr) {
        g_error_free(error);
      }
      RCLCPP_ERROR(
        get_logger(), "Cannot create PTT playback pipeline: %s", detail.c_str());
      stop_ptt_playback_locked();
      next_ptt_retry_ = std::chrono::steady_clock::now() + 3s;
      return false;
    }
    ptt_source_ =
      gst_bin_get_by_name(GST_BIN(ptt_playback_pipeline_), "ptt_audio_source");
    if (ptt_source_ == nullptr) {
      RCLCPP_ERROR(get_logger(), "PTT pipeline has no ptt_audio_source appsrc");
      stop_ptt_playback_locked();
      next_ptt_retry_ = std::chrono::steady_clock::now() + 3s;
      return false;
    }
    const auto state =
      gst_element_set_state(ptt_playback_pipeline_, GST_STATE_PLAYING);
    if (state == GST_STATE_CHANGE_FAILURE) {
      RCLCPP_ERROR(get_logger(), "GStreamer PTT playback pipeline failed to start");
      stop_ptt_playback_locked();
      next_ptt_retry_ = std::chrono::steady_clock::now() + 3s;
      return false;
    }
    return true;
  }

  void stop_ptt_playback()
  {
    std::lock_guard<std::mutex> lock(ptt_mutex_);
    stop_ptt_playback_locked();
  }

  void stop_ptt_playback_locked()
  {
    if (ptt_source_ != nullptr) {
      gst_app_src_end_of_stream(GST_APP_SRC(ptt_source_));
      gst_object_unref(ptt_source_);
      ptt_source_ = nullptr;
    }
    if (ptt_playback_pipeline_ != nullptr) {
      gst_element_set_state(ptt_playback_pipeline_, GST_STATE_NULL);
      gst_object_unref(ptt_playback_pipeline_);
      ptt_playback_pipeline_ = nullptr;
    }
  }

  void stop_pipeline()
  {
#if HOMECAM_HAVE_KVS
    if (video_encoded_sink_ != nullptr) {
      gst_object_unref(video_encoded_sink_);
      video_encoded_sink_ = nullptr;
    }
#endif
    if (video_source_ != nullptr) {
      gst_app_src_end_of_stream(GST_APP_SRC(video_source_));
      gst_object_unref(video_source_);
      video_source_ = nullptr;
    }
    if (pipeline_ != nullptr) {
      gst_element_set_state(pipeline_, GST_STATE_NULL);
      gst_object_unref(pipeline_);
      pipeline_ = nullptr;
    }
  }

  void schedule_video_retry()
  {
    next_video_retry_ = std::chrono::steady_clock::now() + 3s;
  }

  void schedule_audio_retry()
  {
    next_audio_retry_ = std::chrono::steady_clock::now() + 3s;
  }

  bool pipeline_bus_healthy(GstElement * element, const char * const label)
  {
    if (element == nullptr) {
      return false;
    }
    GstBus * bus = gst_element_get_bus(element);
    if (bus == nullptr) {
      RCLCPP_ERROR(get_logger(), "%s pipeline has no GstBus", label);
      return false;
    }

    bool healthy = true;
    while (GstMessage * message = gst_bus_pop_filtered(
        bus, static_cast<GstMessageType>(GST_MESSAGE_ERROR | GST_MESSAGE_EOS)))
    {
      if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_ERROR) {
        GError * error = nullptr;
        gchar * debug = nullptr;
        gst_message_parse_error(message, &error, &debug);
        if (debug != nullptr) {
          RCLCPP_ERROR(
            get_logger(), "%s pipeline error: %s (%s)",
            label, error == nullptr ? "unknown error" : error->message, debug);
          g_free(debug);
        } else {
          RCLCPP_ERROR(
            get_logger(), "%s pipeline error: %s",
            label, error == nullptr ? "unknown error" : error->message);
        }
        if (error != nullptr) {
          g_error_free(error);
        }
      } else {
        RCLCPP_WARN(get_logger(), "%s pipeline reached EOS", label);
      }
      healthy = false;
      gst_message_unref(message);
    }
    gst_object_unref(bus);
    return healthy;
  }

  void maintain_gstreamer_pipelines()
  {
    const auto now = std::chrono::steady_clock::now();
    // Never wait behind signaling HTTP/SDK work on the ROS executor. Retain
    // the last observed peer state until that transport lock is available.
    {
      std::unique_lock<std::mutex> lock(transport_mutex_, std::try_to_lock);
      if (lock.owns_lock()) {
        viewer_connected_ = transport_->peer_connected();
      }
    }
    {
      std::unique_lock<std::mutex> lock(storage_transport_mutex_, std::try_to_lock);
      if (lock.owns_lock()) {
        storage_connected_ = storage_transport_->peer_connected();
      }
    }
    video_demand_ = video_encoding_needed(config_, viewer_connected_, storage_connected_);
    if (!video_demand_ && pipeline_ != nullptr) {
      stop_pipeline();
    }
    if (pipeline_ != nullptr && !pipeline_bus_healthy(pipeline_, "video")) {
      stop_pipeline();
      schedule_video_retry();
    }
    if (audio_capture_pipeline_ != nullptr &&
      !pipeline_bus_healthy(audio_capture_pipeline_, "audio capture"))
    {
      stop_audio_capture();
      schedule_audio_retry();
    }
    if (audio_capture_pipeline_ == nullptr &&
      !shutting_down_.load() && now >= next_audio_retry_)
    {
      start_audio_capture();
    }
  }
#endif

  bool camera_is_healthy() const
  {
    if (!config_.camera_enabled) {
      return true;
    }
    if (!has_frame_.load()) {
      return false;
    }
    const auto age = std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::steady_clock::now() - last_frame_time_);
    return age.count() <= config_.frame_timeout_ms;
  }

  static std::int64_t steady_now_ns()
  {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::steady_clock::now().time_since_epoch()).count();
  }

  static std::int64_t unix_now_ms()
  {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::system_clock::now().time_since_epoch()).count();
  }

  enum class SessionOperation
  {
    kStartOrRefresh,
    kStop
  };

  struct SessionOutcome
  {
    SessionOperation operation{SessionOperation::kStartOrRefresh};
    bool success{false};
    bool transport_replaced{false};
    bool connected_peer_preserved{false};
    bool session_created{false};
    bool desired_available{false};
    bool backend_session_state_known{false};
    bool backend_session_open{false};
    bool permanent_failure{false};
    bool fail_closed{false};
    std::uint64_t request_generation{0};
    std::chrono::steady_clock::time_point transport_started_at{
      std::chrono::steady_clock::time_point::min()};
    DeviceSessionResult session;
    std::string cleanup_session_id;
    std::string closed_session_id;
    std::string error;
  };

  struct StorageSessionOutcome
  {
    SessionOperation operation{SessionOperation::kStartOrRefresh};
    bool success{false};
    bool desired_available{false};
    bool session_created{false};
    bool backend_session_open{false};
    bool permanent_failure{false};
    std::uint64_t request_generation{0};
    std::chrono::steady_clock::time_point transport_started_at{
      std::chrono::steady_clock::time_point::min()};
    DeviceSessionResult session;
    std::string closed_session_id;
    std::string cleanup_session_id;
    std::string error;
  };

  static void append_session_error(
    std::string * const error,
    const std::string & detail)
  {
    if (detail.empty()) {
      return;
    }
    if (!error->empty()) {
      *error += "; ";
    }
    *error += detail;
  }

  static void clear_session_credentials(
    SessionCredentials * const credentials)
  {
    std::fill(
      credentials->access_key_id.begin(),
      credentials->access_key_id.end(), '\0');
    std::fill(
      credentials->secret_access_key.begin(),
      credentials->secret_access_key.end(), '\0');
    std::fill(
      credentials->session_token.begin(),
      credentials->session_token.end(), '\0');
    credentials->access_key_id.clear();
    credentials->secret_access_key.clear();
    credentials->session_token.clear();
    credentials->expires_at_unix_ms = 0;
  }

  void clear_local_session_state()
  {
    active_transport_generation_.store(0U);
    active_stream_mode_ = "idle";
    active_session_expires_at_ms_ = 0;
    active_transport_started_at_ =
      std::chrono::steady_clock::time_point::min();
    active_session_id_.clear();
    cleanup_session_id_.clear();
    backend_session_may_be_open_ = false;
    publish_storage_session_id();
  }

  void fail_closed_active_session(const std::string & reason)
  {
    const std::string session_to_cleanup = active_session_id_;
    session_generation_.fetch_add(1U);
    active_transport_generation_.store(0U);
    {
      std::lock_guard<std::mutex> lock(transport_mutex_);
      transport_->stop();
    }
    clear_local_session_state();
    if (is_valid_session_id(session_to_cleanup)) {
      cleanup_session_id_ = session_to_cleanup;
      backend_session_may_be_open_ = true;
    }
    RCLCPP_ERROR(
      get_logger(), "Device media session stopped fail-closed: %s",
      reason.c_str());
  }

  void schedule_session_retry(const std::string & error)
  {
    ++session_failure_count_;
    const int exponent = std::min(session_failure_count_ - 1, 5);
    const int delay_seconds = std::min(1 << exponent, 30);
    next_session_attempt_ =
      std::chrono::steady_clock::now() +
      std::chrono::seconds(delay_seconds);
    RCLCPP_WARN(
      get_logger(),
      "Device media session failed; retrying in %d s: %s",
      delay_seconds, error.c_str());
  }

  void collect_session_result()
  {
    if (!session_future_.valid() ||
      session_future_.wait_for(0ms) != std::future_status::ready)
    {
      return;
    }

    SessionOutcome outcome;
    try {
      outcome = session_future_.get();
    } catch (const std::exception & exception) {
      outcome.success = false;
      outcome.error =
        std::string("device session worker exception: ") + exception.what();
    }

    if (outcome.fail_closed) {
      clear_session_credentials(&outcome.session.lease.credentials);
      clear_local_session_state();
    }

    if (
      outcome.operation == SessionOperation::kStartOrRefresh &&
      outcome.success &&
      !media_generation_allows_io(
        outcome.request_generation,
        session_generation_.load(),
        media_permitted_.load()))
    {
      {
        std::lock_guard<std::mutex> lock(transport_mutex_);
        transport_->stop();
      }
      active_transport_generation_.store(0U);
      outcome.success = false;
      outcome.transport_replaced = true;
      outcome.cleanup_session_id = outcome.session.session_id;
      outcome.backend_session_state_known = true;
      outcome.backend_session_open = true;
      append_session_error(
        &outcome.error,
        "discarded a stale media session after desired-state change");
    }

    if (outcome.session_created && outcome.backend_session_open) {
      active_session_id_ = outcome.session.session_id;
    }
    if (!outcome.cleanup_session_id.empty()) {
      cleanup_session_id_ = outcome.cleanup_session_id;
    }
    if (outcome.permanent_failure) {
      session_permanent_failure_ = true;
    }
    if (outcome.backend_session_state_known) {
      backend_session_may_be_open_ = outcome.backend_session_open;
    }
    if (
      outcome.session_created &&
      outcome.backend_session_state_known &&
      !outcome.backend_session_open)
    {
      // A successful POST replaced any older backend session. If the new
      // session was then closed, no previously remembered ID remains current.
      active_session_id_.clear();
      cleanup_session_id_.clear();
    }
    if (!outcome.backend_session_open &&
      !outcome.closed_session_id.empty())
    {
      if (active_session_id_ == outcome.closed_session_id) {
        active_session_id_.clear();
      }
      if (cleanup_session_id_ == outcome.closed_session_id) {
        cleanup_session_id_.clear();
      }
    }

    if (outcome.operation == SessionOperation::kStop) {
      active_stream_mode_ = "idle";
      active_session_expires_at_ms_ = 0;
      active_transport_started_at_ =
        std::chrono::steady_clock::time_point::min();
      active_transport_generation_.store(0U);
      publish_storage_session_id();
      if (!outcome.success) {
        if (outcome.permanent_failure) {
          RCLCPP_ERROR(
            get_logger(),
            "Backend session cleanup failed permanently; media remains "
            "fail-closed until restart: %s",
            outcome.error.c_str());
        } else {
          schedule_session_retry(
            "media stopped, but backend session close failed: " +
            outcome.error);
        }
      } else {
        session_failure_count_ = 0;
        next_session_attempt_ =
          std::chrono::steady_clock::time_point::min();
        RCLCPP_INFO(get_logger(), "Device media session stopped");
      }
      return;
    }

    if (
      outcome.desired_available &&
      outcome.request_generation == session_generation_.load() &&
      !shutting_down_.load())
    {
      apply_desired_settings(outcome.session.desired, outcome.success);
    }

    if (!outcome.success) {
      if (outcome.transport_replaced) {
        active_stream_mode_ = "idle";
        active_session_expires_at_ms_ = 0;
        active_transport_started_at_ =
          std::chrono::steady_clock::time_point::min();
        active_transport_generation_.store(0U);
        publish_storage_session_id();
      }
      if (outcome.permanent_failure) {
        RCLCPP_ERROR(
          get_logger(),
          "Device session failed permanently; media remains fail-closed "
          "until restart: %s",
          outcome.error.c_str());
      } else {
        schedule_session_retry(outcome.error);
      }
      return;
    }

    backend_session_may_be_open_ = true;
    active_session_id_ = outcome.session.session_id;
    cleanup_session_id_.clear();
    session_failure_count_ = 0;
    next_session_attempt_ = std::chrono::steady_clock::time_point::min();
    if (outcome.connected_peer_preserved) {
      // Advance only after the transport accepted the new credentials. RTP,
      // PTT and the peer stay intact; failed requests keep the old deadline.
      active_session_expires_at_ms_ = outcome.session.lease.credentials.expires_at_unix_ms;
      RCLCPP_INFO(
        get_logger(),
        "P2P credentials renewed without reconnecting viewer (expires at %ld)",
        static_cast<long>(active_session_expires_at_ms_));
      clear_session_credentials(&outcome.session.lease.credentials);
      return;
    }
    active_stream_mode_ =
      outcome.session.lease.mode == SessionMode::kStorage ?
      "storage" : "p2p";
    active_session_expires_at_ms_ =
      outcome.session.lease.credentials.expires_at_unix_ms;
    active_transport_started_at_ = outcome.transport_started_at;
    active_transport_generation_.store(session_generation_.load());
    publish_storage_session_id();
    RCLCPP_INFO(
      get_logger(),
      "Device media session %s started (refresh before %ld)",
      active_stream_mode_.c_str(),
      static_cast<long>(active_session_expires_at_ms_));
  }

  void launch_session_start_or_refresh(
    const bool preserve_connected_p2p_peer = false)
  {
    DeviceSessionClient * const client = session_client_.get();
    KvsTransport * const transport = transport_.get();
    std::mutex * const transport_mutex = &transport_mutex_;
    std::atomic<bool> * const shutting_down = &shutting_down_;
    std::atomic<bool> * const media_permitted = &media_permitted_;
    std::atomic<std::uint64_t> * const session_generation =
      &session_generation_;
    std::atomic<std::uint64_t> * const active_transport_generation =
      &active_transport_generation_;
    const std::uint64_t request_generation = session_generation_.load();
    const std::string expected_session_id = active_session_id_;
    const bool expected_camera_enabled = config_.camera_enabled;
    const bool expected_microphone_enabled = config_.microphone_enabled;
    const bool expected_monitoring_enabled = config_.monitoring_enabled;
    try {
      session_future_ = std::async(
        std::launch::async,
        [
          client, transport, transport_mutex, shutting_down,
          media_permitted, session_generation,
          active_transport_generation, request_generation,
          expected_session_id, expected_camera_enabled,
          expected_microphone_enabled, expected_monitoring_enabled,
          preserve_connected_p2p_peer
        ]() {
          SessionOutcome outcome;
          bool retain_existing_backend_session = false;
          outcome.operation = SessionOperation::kStartOrRefresh;
          outcome.request_generation = request_generation;
          try {
            long http_status = 0;
            if (!client->create(
              SessionMode::kPeerToPeer,
              MediaAgentNode::unix_now_ms(),
              &outcome.session, &outcome.error, &http_status))
            {
              if (session_create_requires_fail_closed(http_status)) {
                session_generation->fetch_add(1U);
                active_transport_generation->store(0U);
                {
                  std::lock_guard<std::mutex> lock(*transport_mutex);
                  transport->stop();
                }
                outcome.transport_replaced = true;
                outcome.permanent_failure = true;
                outcome.fail_closed = true;
              }
              return outcome;
            }
            outcome.session_created = true;
            outcome.desired_available = true;
            outcome.backend_session_state_known = true;
            outcome.backend_session_open = true;
            const bool backend_camera_enabled =
            outcome.session.desired.camera_enabled.value_or(false);
            const bool desired_matches_request =
            outcome.session.desired.camera_enabled ==
            expected_camera_enabled &&
            outcome.session.desired.microphone_enabled ==
            expected_microphone_enabled &&
            outcome.session.desired.monitoring_enabled ==
            expected_monitoring_enabled;
            const auto request_is_current = [&]() {
              return !shutting_down->load() &&
              backend_camera_enabled &&
              media_generation_allows_io(
                request_generation,
                session_generation->load(),
                media_permitted->load());
            };
            if (!request_is_current()) {
              std::lock_guard<std::mutex> lock(*transport_mutex);
              active_transport_generation->store(0U);
              transport->stop();
              outcome.transport_replaced = true;
              outcome.error =
              "device session cancelled by a newer desired state";
            } else {
              std::lock_guard<std::mutex> lock(*transport_mutex);
              if (request_is_current()) {
                const bool keep_connected_peer =
                preserve_connected_p2p_peer &&
                outcome.session.lease.mode ==
                SessionMode::kPeerToPeer &&
                outcome.session.session_id == expected_session_id &&
                desired_matches_request &&
                transport->peer_connected();
                if (keep_connected_peer) {
                  // Updating credentials must not destroy the peer. A failed
                  // update can retry under its original bounded lease; do not
                  // DELETE the backend session still serving that viewer.
                  retain_existing_backend_session = true;
                  outcome.success = transport->renew_credentials(
                    outcome.session.lease, &outcome.error);
                  outcome.connected_peer_preserved = outcome.success;
                } else {
                  // The POST response can tighten microphone/camera privacy.
                  // Close both directions before replacing the transport;
                  // only the main executor re-opens this generation after
                  // applying desired pipelines.
                  active_transport_generation->store(0U);
                  outcome.transport_replaced = true;
                  outcome.success =
                  transport->start(outcome.session.lease, &outcome.error);
                  if (outcome.success) {
                    outcome.transport_started_at =
                    std::chrono::steady_clock::now();
                  }
                  if (outcome.success && !request_is_current()) {
                    transport->stop();
                    active_transport_generation->store(0U);
                    outcome.success = false;
                    outcome.error =
                    "device session cancelled while signaling connected";
                  }
                }
              } else {
                active_transport_generation->store(0U);
                transport->stop();
                outcome.transport_replaced = true;
                outcome.error =
                "device session cancelled before signaling start";
              }
            }
          } catch (const std::exception & exception) {
            outcome.error =
            std::string("device session worker exception: ") +
            exception.what();
          }
          if (outcome.backend_session_open && !outcome.success &&
            !retain_existing_backend_session)
          {
            try {
              const SessionCloseResult close_result =
              client->close(outcome.session.session_id);
              if (close_result.terminal()) {
                outcome.backend_session_open = false;
                outcome.closed_session_id = outcome.session.session_id;
              } else {
                append_session_error(
                  &outcome.error,
                  "backend session cleanup failed: " +
                  close_result.error);
                if (
                  close_result.disposition ==
                  SessionCloseDisposition::kRetryableFailure)
                {
                  outcome.cleanup_session_id =
                  outcome.session.session_id;
                } else {
                  outcome.permanent_failure = true;
                }
              }
            } catch (const std::exception & exception) {
              outcome.cleanup_session_id = outcome.session.session_id;
              append_session_error(
                &outcome.error,
                std::string("backend session cleanup exception: ") +
                exception.what());
            }
          }
          return outcome;
        });
    } catch (const std::exception & exception) {
      schedule_session_retry(
        std::string("cannot start device session worker: ") +
        exception.what());
    }
  }

  void launch_session_stop(const std::string & session_id)
  {
    DeviceSessionClient * const client = session_client_.get();
    KvsTransport * const transport = transport_.get();
    std::mutex * const transport_mutex = &transport_mutex_;
    try {
      session_future_ = std::async(
        std::launch::async,
        [client, transport, transport_mutex, session_id]() {
          SessionOutcome outcome;
          outcome.operation = SessionOperation::kStop;
          outcome.closed_session_id = session_id;
          try {
            {
              std::lock_guard<std::mutex> lock(*transport_mutex);
              transport->stop();
              outcome.transport_replaced = true;
            }
            if (!is_valid_session_id(session_id)) {
              outcome.permanent_failure = true;
              outcome.error =
              "refusing to close a backend session without a UUIDv4";
              return outcome;
            }
            const SessionCloseResult close_result =
            client->close(session_id);
            outcome.success = close_result.terminal();
            outcome.error = close_result.error;
            if (close_result.terminal()) {
              outcome.backend_session_state_known = true;
              outcome.backend_session_open = false;
            } else if (
              close_result.disposition ==
              SessionCloseDisposition::kRetryableFailure)
            {
              outcome.backend_session_state_known = true;
              outcome.backend_session_open = true;
              outcome.cleanup_session_id = session_id;
            } else {
              outcome.backend_session_state_known = true;
              outcome.backend_session_open = true;
              outcome.permanent_failure = true;
            }
          } catch (const std::exception & exception) {
            outcome.error =
            std::string("device session stop worker exception: ") +
            exception.what();
          }
          return outcome;
        });
    } catch (const std::exception & exception) {
      schedule_session_retry(
        std::string("cannot start device session stop worker: ") +
        exception.what());
    }
  }

  void schedule_storage_session_retry(const std::string & error)
  {
    ++storage_session_failure_count_;
    const int exponent = std::min(storage_session_failure_count_ - 1, 5);
    const int delay_seconds = std::min(1 << exponent, 30);
    next_storage_session_attempt_ =
      std::chrono::steady_clock::now() + std::chrono::seconds(delay_seconds);
    RCLCPP_WARN(
      get_logger(),
      "Storage session failed; retrying independently in %d s: %s",
      delay_seconds, error.c_str());
  }

  void stop_storage_transport()
  {
    storage_transport_generation_.store(0U);
    std::lock_guard<std::mutex> lock(storage_transport_mutex_);
    storage_transport_->stop();
  }

  void launch_storage_session_start_or_refresh()
  {
    DeviceSessionClient * const client = session_client_.get();
    KvsTransport * const transport = storage_transport_.get();
    std::mutex * const transport_mutex = &storage_transport_mutex_;
    std::atomic<bool> * const shutting_down = &shutting_down_;
    std::atomic<bool> * const media_permitted = &media_permitted_;
    std::atomic<std::uint64_t> * const desired_generation = &storage_generation_;
    std::atomic<std::uint64_t> * const transport_generation =
      &storage_transport_generation_;
    const std::uint64_t request_generation = storage_generation_.load();
    const bool expected_camera_enabled = config_.camera_enabled;
    const bool expected_microphone_enabled = config_.microphone_enabled;
    const bool expected_monitoring_enabled = config_.monitoring_enabled;
    try {
      storage_session_future_ = std::async(
        std::launch::async,
        [
          client, transport, transport_mutex, shutting_down, media_permitted,
          desired_generation, transport_generation, request_generation,
          expected_camera_enabled, expected_microphone_enabled,
          expected_monitoring_enabled
        ]() {
          StorageSessionOutcome outcome;
          outcome.request_generation = request_generation;
          try {
            long http_status = 0;
            if (!client->create(
              SessionMode::kStorage, MediaAgentNode::unix_now_ms(),
              &outcome.session, &outcome.error, &http_status))
            {
              outcome.permanent_failure =
              session_create_requires_fail_closed(http_status);
              return outcome;
            }
            outcome.session_created = true;
            outcome.desired_available = true;
            outcome.backend_session_open = true;
            const bool desired_matches_request =
            outcome.session.desired.camera_enabled == expected_camera_enabled &&
            outcome.session.desired.microphone_enabled == expected_microphone_enabled &&
            outcome.session.desired.monitoring_enabled == expected_monitoring_enabled;
            const bool request_is_current =
            !shutting_down->load() &&
            media_permitted->load() &&
            expected_camera_enabled && expected_monitoring_enabled &&
            desired_matches_request &&
            request_generation == desired_generation->load();
            if (!request_is_current) {
              outcome.error =
              "storage session cancelled by a newer desired state";
            } else {
              std::lock_guard<std::mutex> lock(*transport_mutex);
              if (
                !shutting_down->load() && media_permitted->load() &&
                request_generation == desired_generation->load())
              {
                transport_generation->store(0U);
                transport->stop();
                outcome.success =
                transport->start(outcome.session.lease, &outcome.error);
                if (outcome.success) {
                  outcome.transport_started_at =
                  std::chrono::steady_clock::now();
                  if (
                    !shutting_down->load() && media_permitted->load() &&
                    request_generation == desired_generation->load())
                  {
                    transport_generation->store(request_generation);
                  } else {
                    transport->stop();
                    transport_generation->store(0U);
                    outcome.success = false;
                    outcome.error =
                    "storage session cancelled while signaling connected";
                  }
                }
              }
            }
          } catch (const std::exception & exception) {
            outcome.error =
            std::string("storage session worker exception: ") +
            exception.what();
          }
          if (outcome.backend_session_open && !outcome.success) {
            const SessionCloseResult close_result =
            client->close(outcome.session.session_id);
            if (close_result.terminal()) {
              outcome.backend_session_open = false;
              outcome.closed_session_id = outcome.session.session_id;
            } else if (
              close_result.disposition ==
              SessionCloseDisposition::kRetryableFailure)
            {
              outcome.cleanup_session_id = outcome.session.session_id;
              append_session_error(
                &outcome.error,
                "storage backend cleanup failed: " + close_result.error);
            } else {
              outcome.permanent_failure = true;
              append_session_error(
                &outcome.error,
                "storage backend cleanup failed permanently: " +
                close_result.error);
            }
          }
          return outcome;
        });
    } catch (const std::exception & exception) {
      schedule_storage_session_retry(
        std::string("cannot start storage session worker: ") +
        exception.what());
    }
  }

  void launch_storage_session_stop(const std::string & session_id)
  {
    DeviceSessionClient * const client = session_client_.get();
    try {
      storage_session_future_ = std::async(
        std::launch::async,
        [client, session_id]() {
          StorageSessionOutcome outcome;
          outcome.operation = SessionOperation::kStop;
          outcome.closed_session_id = session_id;
          if (!is_valid_session_id(session_id)) {
            outcome.permanent_failure = true;
            outcome.error = "refusing to close a storage session without a UUIDv4";
            return outcome;
          }
          const SessionCloseResult close_result = client->close(session_id);
          outcome.success = close_result.terminal();
          outcome.error = close_result.error;
          outcome.backend_session_open = !close_result.terminal();
          if (!close_result.terminal()) {
            outcome.cleanup_session_id = session_id;
            outcome.permanent_failure =
            close_result.disposition ==
            SessionCloseDisposition::kPermanentFailure;
          }
          return outcome;
        });
    } catch (const std::exception & exception) {
      schedule_storage_session_retry(
        std::string("cannot start storage stop worker: ") + exception.what());
    }
  }

  void collect_storage_session_result()
  {
    if (!storage_session_future_.valid() ||
      storage_session_future_.wait_for(0ms) != std::future_status::ready)
    {
      return;
    }
    StorageSessionOutcome outcome;
    try {
      outcome = storage_session_future_.get();
    } catch (const std::exception & exception) {
      schedule_storage_session_retry(
        std::string("storage session future failed: ") + exception.what());
      return;
    }
    if (
      outcome.desired_available &&
      outcome.request_generation == storage_generation_.load() &&
      !shutting_down_.load())
    {
      apply_desired_settings(outcome.session.desired, outcome.success);
    }
    if (outcome.operation == SessionOperation::kStop) {
      storage_backend_session_may_be_open_ = outcome.backend_session_open;
      storage_cleanup_session_id_ = outcome.cleanup_session_id;
      if (!outcome.success) {
        if (outcome.permanent_failure) {
          storage_session_permanent_failure_ = true;
          RCLCPP_ERROR(
            get_logger(), "Storage cleanup failed permanently: %s",
            outcome.error.c_str());
        } else {
          schedule_storage_session_retry(outcome.error);
        }
      }
      return;
    }
    if (
      outcome.success &&
      outcome.request_generation == storage_generation_.load() &&
      config_.camera_enabled && config_.monitoring_enabled)
    {
      storage_session_id_ = outcome.session.session_id;
      storage_cleanup_session_id_.clear();
      storage_backend_session_may_be_open_ = true;
      storage_session_expires_at_ms_ =
        outcome.session.lease.credentials.expires_at_unix_ms;
      storage_transport_started_at_ = outcome.transport_started_at;
      storage_session_failure_count_ = 0;
      next_storage_session_attempt_ =
        std::chrono::steady_clock::time_point::min();
      clear_session_credentials(&outcome.session.lease.credentials);
      publish_storage_session_id();
      if (
        storage_requested_at_ !=
        std::chrono::steady_clock::time_point::min())
      {
        const auto startup_ms =
          std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::steady_clock::now() - storage_requested_at_).count();
        RCLCPP_INFO(
          get_logger(), "Storage transport became ready after %ld ms",
          static_cast<long>(startup_ms));
        storage_requested_at_ =
          std::chrono::steady_clock::time_point::min();
      }
      RCLCPP_INFO(
        get_logger(), "Independent KVS storage session started: %s",
        storage_session_id_.c_str());
      return;
    }
    storage_transport_generation_.store(0U);
    if (outcome.session_created || outcome.permanent_failure) {
      stop_storage_transport();
      storage_session_id_.clear();
      storage_session_expires_at_ms_ = 0;
      storage_transport_started_at_ =
        std::chrono::steady_clock::time_point::min();
      publish_storage_session_id();
    }
    if (outcome.session_created && outcome.backend_session_open) {
      storage_cleanup_session_id_ = outcome.cleanup_session_id.empty() ?
        outcome.session.session_id : outcome.cleanup_session_id;
      storage_backend_session_may_be_open_ = true;
    }
    if (outcome.permanent_failure) {
      storage_session_permanent_failure_ = true;
      RCLCPP_ERROR(
        get_logger(), "Storage session failed permanently: %s",
        outcome.error.c_str());
    } else {
      schedule_storage_session_retry(outcome.error);
    }
    clear_session_credentials(&outcome.session.lease.credentials);
  }

  void maintain_storage_session()
  {
    collect_storage_session_result();
#if !(HOMECAM_HAVE_KVS && HOMECAM_HAVE_GSTREAMER)
    return;
#else
    if (!storage_transport_->implemented() || !session_client_->available() ||
      shutting_down_.load() || storage_session_future_.valid() ||
      storage_session_permanent_failure_)
    {
      return;
    }
    const auto now_steady = std::chrono::steady_clock::now();
    if (now_steady < next_storage_session_attempt_) {return;}
    if (!storage_cleanup_session_id_.empty()) {
      launch_storage_session_stop(storage_cleanup_session_id_);
      return;
    }
    const bool storage_wanted =
      desired_state_confirmed_ && config_.camera_enabled &&
      config_.monitoring_enabled && media_inputs_ready();
    if (!storage_wanted) {
      if (!storage_session_id_.empty()) {
        const std::string session_id = storage_session_id_;
        storage_generation_.fetch_add(1U);
        stop_storage_transport();
        storage_session_id_.clear();
        storage_session_expires_at_ms_ = 0;
        storage_transport_started_at_ =
          std::chrono::steady_clock::time_point::min();
        publish_storage_session_id();
        launch_storage_session_stop(session_id);
      }
      return;
    }
    const std::int64_t now = unix_now_ms();
    std::int64_t age_ms = -1;
    if (storage_transport_started_at_ !=
      std::chrono::steady_clock::time_point::min())
    {
      age_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        now_steady - storage_transport_started_at_).count();
    }
    constexpr std::int64_t refresh_age_ms = 50LL * 60LL * 1000LL;
    constexpr std::int64_t hard_age_ms = 55LL * 60LL * 1000LL;
    constexpr std::int64_t refresh_margin_ms = 300'000;
    bool restart_required = false;
    if (!storage_session_id_.empty()) {
      std::lock_guard<std::mutex> lock(storage_transport_mutex_);
      restart_required = storage_transport_->restart_required();
    }
    if (
      storage_session_id_.empty() || restart_required ||
      storage_transport_generation_.load() != storage_generation_.load() ||
      storage_session_refresh_due(age_ms, refresh_age_ms) ||
      storage_session_hard_expired(age_ms, hard_age_ms) ||
      session_lease_expired(
        now + refresh_margin_ms,
        storage_session_expires_at_ms_))
    {
      if (storage_session_hard_expired(age_ms, hard_age_ms) ||
        session_lease_expired(now, storage_session_expires_at_ms_))
      {
        stop_storage_transport();
      }
      launch_storage_session_start_or_refresh();
    }
#endif
  }

  bool media_inputs_ready() const
  {
#if HOMECAM_HAVE_KVS && HOMECAM_HAVE_GSTREAMER
    // Signaling must precede encoding: waiting for pipeline_ here would
    // deadlock the first viewer/storage connection with demand-driven video.
    return config_.camera_enabled &&
           camera_is_healthy() &&
           audio_capture_pipeline_ != nullptr;
#else
    return false;
#endif
  }

  void maintain_device_session()
  {
    collect_session_result();
#if !(HOMECAM_HAVE_KVS && HOMECAM_HAVE_GSTREAMER)
    return;
#else
    const std::int64_t now = unix_now_ms();
    const auto now_steady = std::chrono::steady_clock::now();
    constexpr std::int64_t storage_refresh_age_ms = 50LL * 60LL * 1000LL;
    constexpr std::int64_t storage_hard_age_ms = 55LL * 60LL * 1000LL;
    std::int64_t active_transport_age_ms = -1;
    if (
      active_stream_mode_ == "storage" &&
      active_transport_started_at_ !=
      std::chrono::steady_clock::time_point::min())
    {
      active_transport_age_ms =
        std::chrono::duration_cast<std::chrono::milliseconds>(
        now_steady - active_transport_started_at_).count();
    }
    if (storage_session_hard_expired(
        active_transport_age_ms, storage_hard_age_ms))
    {
      fail_closed_active_session(
        "KVS storage session exceeded the 55 minute hard lifetime");
    }
    if (
      active_stream_mode_ != "idle" &&
      session_lease_expired(now, active_session_expires_at_ms_))
    {
      fail_closed_active_session("temporary device session lease expired");
    }

    if (!transport_->implemented() || !session_client_->available() ||
      shutting_down_.load() || session_future_.valid() ||
      session_permanent_failure_)
    {
      return;
    }

    if (now_steady < next_session_attempt_) {
      return;
    }

    if (!cleanup_session_id_.empty()) {
      launch_session_stop(cleanup_session_id_);
      return;
    }

    if (!media_inputs_ready()) {
      if (active_stream_mode_ != "idle" ||
        backend_session_may_be_open_ ||
        !active_session_id_.empty())
      {
        launch_session_stop(active_session_id_);
      }
      return;
    }

    if (active_stream_mode_ == "idle" &&
      backend_session_may_be_open_)
    {
      if (!active_session_id_.empty()) {
        launch_session_stop(active_session_id_);
      }
      return;
    }

    bool peer_connected = false;
    if (active_stream_mode_ != "idle") {
      std::lock_guard<std::mutex> lock(transport_mutex_);
      if (transport_->restart_required()) {
        active_session_expires_at_ms_ = 0;
        RCLCPP_WARN_THROTTLE(
          get_logger(), *get_clock(), 10000,
          "KVS cleanup/signaling worker exited; refreshing the device session");
      } else {
        peer_connected = transport_->peer_connected();
      }
    }

    const std::string wanted_mode = "p2p";
    constexpr std::int64_t refresh_margin_ms = 300'000;
    const bool no_session = active_stream_mode_ == "idle";
    const bool mode_changed =
      !no_session && active_stream_mode_ != wanted_mode;
    if (no_session || mode_changed) {
      launch_session_start_or_refresh();
      return;
    }
    const SessionMode session_mode =
      active_stream_mode_ == "storage" ?
      SessionMode::kStorage : SessionMode::kPeerToPeer;
    if (
      session_mode == SessionMode::kStorage &&
      storage_session_refresh_due(
        active_transport_age_ms, storage_refresh_age_ms))
    {
      RCLCPP_INFO(
        get_logger(),
        "Refreshing KVS storage session after %ld ms of active lifetime",
        static_cast<long>(active_transport_age_ms));
      launch_session_start_or_refresh();
      return;
    }
    const SessionRefreshDecision refresh_decision = decide_session_refresh(
      session_mode,
      peer_connected,
      now,
      active_session_expires_at_ms_,
      refresh_margin_ms);
    if (refresh_decision == SessionRefreshDecision::kFailClosed) {
      fail_closed_active_session("temporary device session lease expired");
      return;
    }
    if (refresh_decision == SessionRefreshDecision::kNotDue) {
      return;
    }
    // Also preserve a peer that connects during the HTTP renewal request.
    const bool preserve_peer_if_it_connects_during_request =
      session_mode == SessionMode::kPeerToPeer &&
      active_session_expires_at_ms_ > now;
    launch_session_start_or_refresh(
      preserve_peer_if_it_connects_during_request);
#endif
  }

  void maintain_media_runtime()
  {
    // Heartbeats keep flowing while KVS signaling is in progress, and their
    // desired state is collected at the 250 ms runtime cadence.
    collect_heartbeat_result();
    maintain_web_talk();
#if HOMECAM_HAVE_GSTREAMER
    maintain_gstreamer_pipelines();
#endif
    maintain_device_session();
    maintain_storage_session();
  }

  void publish_heartbeat()
  {
    collect_heartbeat_result();
    maintain_web_talk();
    publish_storage_session_id();
    HeartbeatStatus status;
    status.device_id = config_.device_id;
    status.camera_enabled = config_.camera_enabled;
    status.microphone_enabled = config_.microphone_enabled;
    status.monitoring_enabled = config_.monitoring_enabled;
    status.camera_healthy = camera_is_healthy();
    bool transport_running = false;
    bool storage_transport_running = false;
    {
      // initSignaling can block while the network retries. Heartbeat must
      // remain independent so a camera/privacy change can cancel that start.
      std::unique_lock<std::mutex> lock(
        transport_mutex_, std::try_to_lock);
      if (lock.owns_lock()) {
        transport_running = transport_->running();
      }
      status.media_healthy =
        status.camera_healthy &&
        transport_->implemented() &&
        transport_running;
    }
    {
      std::unique_lock<std::mutex> lock(
        storage_transport_mutex_, std::try_to_lock);
      if (lock.owns_lock()) {
        storage_transport_running = storage_transport_->media_flowing();
      }
    }
    status.p2p_healthy =
      status.camera_healthy && transport_->implemented() && transport_running;
    status.storage_healthy =
      status.camera_healthy && config_.monitoring_enabled &&
      storage_transport_->implemented() && storage_transport_running;
    status.source_profile = config_.source_profile;
    status.image_topic = config_.image_topic;
    status.stream_mode =
      transport_running ? active_stream_mode_ : "idle";
    status.frames_received = frames_received_.load();
    if (fall_bridge_) {
      status.fall_settings_report = fall_bridge_->report_payload(steady_now_ns() / 1e9);
    }
    if (!talk_lease_id_.empty()) {
      status.talk_report = {{"leaseId", talk_lease_id_},
        {"ready", steady_now_ns() + 500000000 < ptt_allowed_until_ns_.load()}};
    }
#if HOMECAM_HAVE_GSTREAMER
    const std::string local_state =
      pipeline_ != nullptr ? "encoding_local" :
      camera_is_healthy() ? "waiting_for_consumer" : "waiting_for_camera";
#else
    const std::string local_state = "health_only";
#endif
    if (media_settings_revision_) {
      bool video_ready = false;
      bool audio_ready = false;
#if HOMECAM_HAVE_GSTREAMER
      const auto playing = [](GstElement * pipeline) {
          if (pipeline == nullptr) {return false;}
          GstState state = GST_STATE_NULL;
          return gst_element_get_state(pipeline, &state, nullptr, 0) != GST_STATE_CHANGE_FAILURE &&
                 state == GST_STATE_PLAYING;
        };
      // Camera OFF requires the pipeline to have actually been destroyed.
      video_ready = config_.camera_enabled ?
        (camera_is_healthy() && (!video_demand_ || playing(pipeline_))) : pipeline_ != nullptr;
      audio_ready = playing(audio_capture_pipeline_);
#endif
      const bool applied = media_settings_apply_ready(status, video_ready, audio_ready);
      status.media_settings_report = {{"runtimeId", media_runtime_id_},
        {"sequence", std::to_string(++media_report_sequence_)},
        {"requestedRevision", std::to_string(*media_settings_revision_)}, {"applied", applied},
        {"cameraEnabled", config_.camera_enabled}, {"microphoneEnabled", config_.microphone_enabled},
        {"monitoringEnabled", config_.monitoring_enabled},
        {"reasonCode", applied ? "applied" : "local_media_unavailable"}, {"reportAgeS", 0.0}};
    }

    if (!status.camera_healthy) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "Camera is unhealthy: no recent frame received on %s",
        config_.image_topic.c_str());
    }
    RCLCPP_DEBUG(
      get_logger(),
      "health frames=%lu camera_info=%s odom=%s state=%s",
      static_cast<unsigned long>(status.frames_received),
      camera_info_received_.load() ? "yes" : "no",
      odom_received_.load() ? "yes" : "no",
      local_state.c_str());

    if (heartbeat_relay_enabled_) {
      const double now = steady_now_ns() / 1e9;
      // No answer for as long as the HTTPS heartbeat waited (10 s) counts as
      // the same timeout: robot_cloud_sync or the web is not answering.
      if (now - std::max(last_heartbeat_reply_at_, last_heartbeat_timeout_at_) >=
        kHeartbeatReplyTimeoutS)
      {
        HeartbeatOutcome outcome;
        outcome.failure_code = "server_timeout";
        outcome.error = "no heartbeat reply from robot_cloud_sync";
        outcome.requested_at = now - kHeartbeatReplyTimeoutS;
        outcome.observed_at = now;
        heartbeat_outcomes_.push_back(std::move(outcome));
        last_heartbeat_timeout_at_ = now;
      }
      std_msgs::msg::String message;
      message.data = heartbeat_relay_request(status, ++heartbeat_sequence_);
      heartbeat_requests_->publish(message);
    }
  }

  struct HeartbeatOutcome
  {
    bool success{false};
    DesiredDeviceSettings desired;
    std::string error;
    std::string failure_code{"server_transport_error"};
    double observed_at{0};
    double requested_at{0};
  };

  /** robot_cloud_sync's answer, newest only; handled with the timers as before. */
  void receive_heartbeat_reply(const std::string & data)
  {
    HeartbeatRelayReply reply;
    std::string error;
    if (!parse_heartbeat_relay_reply(data, &reply, &error)) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "Ignoring an invalid heartbeat reply: %s", error.c_str());
      return;
    }
    if (reply.sequence <= last_heartbeat_reply_sequence_ ||
      reply.sequence > heartbeat_sequence_)
    {
      return;  // Late or foreign: a newer answer was already taken.
    }
    last_heartbeat_reply_sequence_ = reply.sequence;
    last_heartbeat_reply_at_ = steady_now_ns() / 1e9;
    HeartbeatOutcome outcome;
    outcome.success = reply.success;
    outcome.desired = std::move(reply.desired);
    outcome.error = std::move(reply.error);
    outcome.failure_code = std::move(reply.failure_code);
    outcome.requested_at = reply.requested_at;
    outcome.observed_at = reply.observed_at;
    heartbeat_outcomes_.push_back(std::move(outcome));
    while (heartbeat_outcomes_.size() > kMaximumPendingHeartbeats) {
      heartbeat_outcomes_.pop_front();
    }
  }

  void collect_heartbeat_result()
  {
    while (!heartbeat_outcomes_.empty()) {
      HeartbeatOutcome outcome = std::move(heartbeat_outcomes_.front());
      heartbeat_outcomes_.pop_front();
      handle_heartbeat_outcome(outcome);
    }
  }

  void handle_heartbeat_outcome(HeartbeatOutcome & outcome)
  {
    // Answers and local timeouts are both in steady time; keep them in order.
    outcome.observed_at = std::max(outcome.observed_at, last_heartbeat_observed_at_);
    last_heartbeat_observed_at_ = outcome.observed_at;
    if (fall_bridge_) {
      fall_snapshots_->publish(fall_bridge_->update(
        outcome.desired, outcome.failure_code, outcome.observed_at));
    }
    if (!outcome.success) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 10000,
        "Device heartbeat failed: %s", outcome.error.c_str());
      return;
    }
    apply_desired_settings(outcome.desired, false);
    // A slow answer must not restart the server's remaining lease time.
    const double until = outcome.requested_at + outcome.desired.talk_remaining_ms / 1000.0;
    const auto id = until > steady_now_ns() / 1e9 ? outcome.desired.talk_lease_id : "";
    if (id != talk_lease_id_) {
      stop_web_talk_playback();
      talk_next_control_at_ = 0;
    }
    talk_lease_id_ = id;
    talk_lease_until_ = until;
  }

  void stop_web_talk_playback()
  {
    ptt_allowed_until_ns_.store(0);
#if HOMECAM_HAVE_GSTREAMER
    stop_ptt_playback();
#endif
  }

  void maintain_web_talk()
  {
    const double now = steady_now_ns() / 1e9;
    const bool active = !talk_lease_id_.empty() && now + 0.6 < talk_lease_until_ &&
      media_generation_allows_io(active_transport_generation_.load(),
      session_generation_.load(), media_permitted_.load());
    if (!active || !web_talk_client_->service_is_ready() ||
      steady_now_ns() >= ptt_allowed_until_ns_.load())
    {
      stop_web_talk_playback();
    }
    if (talk_future_.valid()) {
      if (talk_future_.wait_for(0ms) == std::future_status::ready) {
        bool accepted = false;
        try {
          accepted = talk_future_.get()->accepted;
        } catch (const std::exception &) {
          // A lost STT service must not leave the remote speaker enabled.
        }
        talk_future_ = {};
        if (accepted && talk_request_active_ && active && web_talk_client_->service_is_ready() &&
          talk_request_lease_ == talk_lease_id_ && now + 0.6 < talk_request_until_)
        {
          // Stop playback before STT's lease expires, including its buffered tail.
          ptt_allowed_until_ns_.store(static_cast<std::int64_t>(
              (std::min(talk_request_until_, talk_lease_until_) - 0.6) * 1e9));
        } else {
          stop_web_talk_playback();
        }
      } else if (now >= talk_request_at_ + 1.0) {
        web_talk_client_->remove_pending_request(talk_request_id_);
        talk_future_ = {};
        stop_web_talk_playback();
      } else {
        return;
      }
    }
    if ((active && now < talk_next_control_at_) ||
      (!active && talk_controlled_lease_.empty()) || !web_talk_client_->service_is_ready())
    {
      return;
    }
    auto request = std::make_shared<WebTalkControl::Request>();
    request->lease_id = active ? talk_lease_id_ : talk_controlled_lease_;
    request->active = active;
    request->ttl_s = active ? std::min(3.0, talk_lease_until_ - now) : 0.0;
    try {
      auto pending = web_talk_client_->async_send_request(request);
      talk_request_id_ = pending.request_id;
      talk_future_ = pending.share();
      talk_request_lease_ = request->lease_id;
      talk_request_active_ = active;
      talk_request_at_ = now;
      talk_request_until_ = now + request->ttl_s;
      talk_controlled_lease_ = active ? talk_lease_id_ : "";
      talk_next_control_at_ = now + 1.0;
    } catch (const std::exception &) {
      stop_web_talk_playback();
    }
  }

  void apply_desired_settings(
    const DesiredDeviceSettings & desired,
    const bool transport_matches_desired)
  {
    const bool first_confirmed_state = !desired_state_confirmed_;
    desired_state_confirmed_ = true;
    const bool camera_changed =
      desired.camera_enabled.has_value() &&
      *desired.camera_enabled != config_.camera_enabled;
    const bool microphone_changed =
      desired.microphone_enabled.has_value() &&
      *desired.microphone_enabled != config_.microphone_enabled;
    const bool monitoring_changed =
      desired.monitoring_enabled.has_value() &&
      *desired.monitoring_enabled != config_.monitoring_enabled;
    const bool media_state_changed = camera_changed || microphone_changed;
    const bool storage_state_changed = camera_changed || monitoring_changed;
    const bool next_camera_enabled =
      desired.camera_enabled.value_or(config_.camera_enabled);
    const bool next_monitoring_enabled =
      desired.monitoring_enabled.value_or(config_.monitoring_enabled);
    if (storage_state_changed || first_confirmed_state) {
      if (next_camera_enabled && next_monitoring_enabled) {
        storage_requested_at_ = std::chrono::steady_clock::now();
        RCLCPP_INFO(
          get_logger(),
          "Storage requested; waiting for an authenticated KVS transport");
      } else {
        storage_requested_at_ =
          std::chrono::steady_clock::time_point::min();
      }
    }
    if (media_state_changed) {
      // Invalidate both outbound frames and inbound PTT before changing any
      // pipeline. A session worker can only re-enable I/O for this generation.
      session_generation_.fetch_add(1U);
      if (p2p_sender_) {
        p2p_sender_->clear();
      }
    }
    if (storage_state_changed) {
      storage_generation_.fetch_add(1U);
      storage_transport_generation_.store(0U);
      if (storage_sender_) {
        storage_sender_->clear();
      }
      if (!storage_session_id_.empty()) {
        storage_session_expires_at_ms_ = 0;
      }
    }

    bool detector_state_may_have_changed = first_confirmed_state;
    if (camera_changed) {
      config_.camera_enabled = *desired.camera_enabled;
      media_permitted_.store(config_.camera_enabled);
      detector_state_may_have_changed = true;
#if HOMECAM_HAVE_GSTREAMER
      if (!config_.camera_enabled) {
        stop_pipeline();
        stop_ptt_playback();
      }
#endif
      RCLCPP_INFO(
        get_logger(), "Backend desired camera state applied: %s",
        config_.camera_enabled ? "on" : "off");
    }
    if (microphone_changed) {
      config_.microphone_enabled = *desired.microphone_enabled;
#if HOMECAM_HAVE_GSTREAMER
      start_audio_capture();
#endif
      RCLCPP_INFO(
        get_logger(), "Backend desired microphone state applied: %s",
        config_.microphone_enabled ? "on" : "silent-track");
    }
    if (monitoring_changed) {
      config_.monitoring_enabled = *desired.monitoring_enabled;
      detector_state_may_have_changed = true;
      RCLCPP_INFO(
        get_logger(), "Backend desired monitoring state applied: %s",
        config_.monitoring_enabled ? "on" : "off");
    }
    if (
      media_state_changed &&
      !transport_matches_desired &&
      active_stream_mode_ != "idle")
    {
      // Force a fresh backend snapshot even when only microphone state changed.
      active_session_expires_at_ms_ = 0;
    }
    if (detector_state_may_have_changed) {
      publish_monitoring_state();
    }
    if (desired.media_settings_revision) {
      media_settings_revision_ = desired.media_settings_revision;
    } else if (camera_changed || microphone_changed || monitoring_changed) {
      // Session responses do not carry a revision. A changed session snapshot
      // must be confirmed by the next heartbeat before we report application.
      media_settings_revision_.reset();
    }
  }

  void publish_monitoring_state()
  {
    std_msgs::msg::Bool message;
    message.data =
      detector_monitoring_enabled(config_, desired_state_confirmed_);
    monitoring_publisher_->publish(message);
  }

  void publish_storage_session_id()
  {
    std_msgs::msg::String message;
    if (
      config_.camera_enabled &&
      config_.monitoring_enabled &&
      is_valid_session_id(storage_session_id_))
    {
      message.data = storage_session_id_;
    }
    storage_session_publisher_->publish(message);
  }

  MediaConfig config_;
  bool video_demand_{false};
  bool viewer_connected_{false};
  bool storage_connected_{false};
  bool heartbeat_relay_enabled_{false};
  rclcpp::Publisher<std_msgs::msg::String>::SharedPtr heartbeat_requests_;
  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr heartbeat_replies_;
  std::uint64_t heartbeat_sequence_{0};
  std::uint64_t last_heartbeat_reply_sequence_{0};
  double last_heartbeat_reply_at_{0};
  double last_heartbeat_timeout_at_{0};
  double last_heartbeat_observed_at_{0};
  std::deque<HeartbeatOutcome> heartbeat_outcomes_;
  std::unique_ptr<FallSettingsBridge> fall_bridge_;
  rclcpp::Publisher<FallSettingsBridge::Snapshot>::SharedPtr fall_snapshots_;
  rclcpp::Subscription<FallSettingsBridge::Report>::SharedPtr fall_reports_;
  std::unique_ptr<DeviceSessionClient> session_client_;
  std::unique_ptr<KvsTransport> transport_;
  std::unique_ptr<KvsTransport> storage_transport_;
  std::unique_ptr<TransportSender> p2p_sender_;
  std::unique_ptr<TransportSender> storage_sender_;
  rclcpp::Client<WebTalkControl>::SharedPtr web_talk_client_;
  rclcpp::Client<WebTalkControl>::SharedFuture talk_future_;
  std::int64_t talk_request_id_{0};
  std::string talk_lease_id_;
  double talk_lease_until_{0};
  std::string talk_controlled_lease_;
  std::string talk_request_lease_;
  bool talk_request_active_{false};
  double talk_request_at_{0};
  double talk_request_until_{0};
  double talk_next_control_at_{0};
  std::atomic<std::int64_t> ptt_allowed_until_ns_{0};
  std::future<SessionOutcome> session_future_;
  std::future<StorageSessionOutcome> storage_session_future_;
  std::mutex transport_mutex_;
  std::mutex storage_transport_mutex_;
  std::atomic<bool> shutting_down_{false};
  std::atomic<bool> media_permitted_{false};
  std::atomic<PttPlayout> ptt_mode_{PttPlayout::kAdaptive};  // ptt_playout_mode
  std::atomic<std::int64_t> ptt_delay_ns_{300'000'000};  // ptt_playout_delay_ms
  std::atomic<bool> ptt_plc_{true};  // ptt_plc
  std::atomic<bool> ptt_fec_{false};  // ptt_fec
  rclcpp::node_interfaces::OnSetParametersCallbackHandle::SharedPtr ptt_mode_callback_;
  std::atomic<std::uint64_t> session_generation_{1U};
  std::atomic<std::uint64_t> active_transport_generation_{0U};
  std::atomic<std::uint64_t> storage_generation_{1U};
  std::atomic<std::uint64_t> storage_transport_generation_{0U};
  std::string active_stream_mode_{"idle"};
  std::string active_session_id_;
  std::string cleanup_session_id_;
  std::string storage_session_id_;
  std::string storage_cleanup_session_id_;
  std::int64_t storage_session_expires_at_ms_{0};
  std::chrono::steady_clock::time_point storage_transport_started_at_{
    std::chrono::steady_clock::time_point::min()};
  std::chrono::steady_clock::time_point storage_requested_at_{
    std::chrono::steady_clock::time_point::min()};
  bool storage_backend_session_may_be_open_{false};
  bool storage_session_permanent_failure_{false};
  int storage_session_failure_count_{0};
  std::chrono::steady_clock::time_point next_storage_session_attempt_{
    std::chrono::steady_clock::time_point::min()};
  std::int64_t active_session_expires_at_ms_{0};
  std::chrono::steady_clock::time_point active_transport_started_at_{
    std::chrono::steady_clock::time_point::min()};
  bool backend_session_may_be_open_{false};
  bool desired_state_confirmed_{false};
  std::optional<std::uint64_t> media_settings_revision_;
  std::uint64_t media_report_sequence_{0};
  const std::string media_runtime_id_{"media-" + std::to_string(
      std::chrono::system_clock::now().time_since_epoch().count()) + "-" +
    std::to_string(std::random_device{}())};
  bool session_permanent_failure_{false};
  int session_failure_count_{0};
  std::chrono::steady_clock::time_point next_session_attempt_{
    std::chrono::steady_clock::time_point::min()};
  std::chrono::steady_clock::time_point demo_until_{};
  rclcpp::Subscription<sensor_msgs::msg::Image>::SharedPtr demo_subscription_;
  rclcpp::Subscription<sensor_msgs::msg::Image>::SharedPtr image_subscription_;
  rclcpp::Subscription<sensor_msgs::msg::CameraInfo>::SharedPtr
    camera_info_subscription_;
  rclcpp::Subscription<nav_msgs::msg::Odometry>::SharedPtr odom_subscription_;
  rclcpp::Publisher<std_msgs::msg::Bool>::SharedPtr monitoring_publisher_;
  rclcpp::Publisher<std_msgs::msg::String>::SharedPtr
    storage_session_publisher_;
  rclcpp::TimerBase::SharedPtr heartbeat_timer_;
  rclcpp::TimerBase::SharedPtr session_timer_;
  std::atomic<std::uint64_t> frames_received_{0};
  std::atomic<bool> has_frame_{false};
  std::atomic<bool> camera_info_received_{false};
  std::atomic<bool> odom_received_{false};
  SharedMediaTimeline media_timeline_;
  AudioCaptureTimeline audio_timeline_;
  std::chrono::steady_clock::time_point last_frame_time_{
    std::chrono::steady_clock::now()};

#if HOMECAM_HAVE_GSTREAMER
  GstElement * pipeline_{nullptr};
  GstElement * video_source_{nullptr};
#if HOMECAM_HAVE_KVS
  GstElement * video_encoded_sink_{nullptr};
  GstElement * audio_encoded_sink_{nullptr};
#endif
  GstElement * audio_capture_pipeline_{nullptr};
  GstElement * ptt_playback_pipeline_{nullptr};
  GstElement * ptt_source_{nullptr};
  // About six 20 ms frames: enough for Wi-Fi bunching, short enough to talk.
  PlayoutSchedule ptt_schedule_{120'000'000};
  PttPlayout ptt_pipeline_mode_{PttPlayout::kArrival};  // What playback was built for.
  bool ptt_pipeline_plc_{true};
  bool ptt_pipeline_fec_{false};
  BufferedPlayout ptt_buffer_{300'000'000};
  AdaptivePlayout ptt_adaptive_;
  struct PttStats
  {
    std::int64_t window_start_ns{0};
    std::int64_t last_arrival_ns{0};
    std::int64_t max_gap_ns{0};
    std::int64_t max_late_ns{0};
    std::int64_t delay_ns{0};
    std::int64_t target_ns{0};
    int frames{0};
    int dropped_late{0};
    int skipped{0};
    int reanchored{0};
    int concealed{0};
  } ptt_stats_;
  std::mutex ptt_mutex_;
  VideoFormat format_;
  std::chrono::steady_clock::time_point next_video_retry_{
    std::chrono::steady_clock::time_point::min()};
  std::chrono::steady_clock::time_point next_audio_retry_{
    std::chrono::steady_clock::time_point::min()};
  std::chrono::steady_clock::time_point next_ptt_retry_{
    std::chrono::steady_clock::time_point::min()};
#endif
};

}  // namespace homecam_media_agent

int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  try {
    rclcpp::spin(std::make_shared<homecam_media_agent::MediaAgentNode>());
  } catch (const std::exception & exception) {
    RCLCPP_FATAL(
      rclcpp::get_logger("homecam_media_agent"),
      "Agent terminated during startup: %s", exception.what());
    rclcpp::shutdown();
    return 1;
  }
  rclcpp::shutdown();
  return 0;
}
