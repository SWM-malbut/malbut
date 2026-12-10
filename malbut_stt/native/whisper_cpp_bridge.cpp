// ABI 4: bounded observations of actual native silence decisions and seeks.
#include "whisper.h"
#include "whisper_trace.h"
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <new>

namespace {
struct Bridge {
    whisper_context * context;
    std::atomic<bool> cancelled{false};
    std::array<mb_whisper_window, 64> windows{};
    int window_count = 0;
    bool trace_truncated = false;
};

struct Observe {
    explicit Observe(Bridge * bridge) {
        mb_whisper_trace_set([](const mb_whisper_window * window, void * data) {
            auto * b = static_cast<Bridge *>(data);
            if (b->window_count < (int) b->windows.size()) {
                b->windows[b->window_count++] = *window;
            } else {
                b->trace_truncated = true;
            }
        }, bridge);
    }
    ~Observe() { mb_whisper_trace_set(nullptr, nullptr); }
};

struct Decode {
    Bridge * bridge;
    std::chrono::steady_clock::time_point started;
    double timeout_s;

    int status() const {
        if (bridge->cancelled.load()) return -100;
        if (std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count()
                >= timeout_s) return -101;
        return 0;
    }
};

bool abort_decode(void * data) {
    return static_cast<Decode *>(data)->status() != 0;
}

whisper_context * unwrap(void * context) {
    return context ? static_cast<Bridge *>(context)->context : nullptr;
}

// Shrink encoder/cross-attention context to 256-aligned tiers (matching
// GGML_PAD(..., 256) in whisper.cpp Flash Attention) with >= 1.5 s headroom.
// Never drop below 512: 256 degraded Korean CER on Jetson CUDA.
int select_audio_ctx(int sample_count) {
    const double duration_s = sample_count / 16000.0;
    if (duration_s <= 8.5) return 512;
    if (duration_s <= 13.5) return 768;
    if (duration_s <= 18.5) return 1024;
    return 0;  // Full 30 s (1500 frames).
}
}

extern "C" {

int mb_whisper_abi_version() { return 4; }

void * mb_whisper_create(const char * model_path, int use_gpu) {
    if (!model_path) return nullptr;
    try {
        whisper_context_params params = whisper_context_default_params();
        params.use_gpu = use_gpu != 0;
        params.flash_attn = true;
        whisper_context * context = whisper_init_from_file_with_params(model_path, params);
        if (!context) return nullptr;
        Bridge * bridge = new (std::nothrow) Bridge{context};
        if (!bridge) whisper_free(context);
        return bridge;
    } catch (...) {
        return nullptr;
    }
}

void mb_whisper_free(void * context) {
    if (!context) return;
    try {
        auto * bridge = static_cast<Bridge *>(context);
        if (bridge->context) whisper_free(bridge->context);
        delete bridge;
    } catch (...) {
    }
}

void mb_whisper_reset_cancel(void * context) {
    if (!context) return;
    static_cast<Bridge *>(context)->cancelled.store(false);
}

void mb_whisper_cancel(void * context) {
    if (!context) return;
    static_cast<Bridge *>(context)->cancelled.store(true);
}

int mb_whisper_transcribe(void * context, const float * samples, int count,
                         int threads, const char * initial_prompt, double timeout_s) {
    if (!context || !unwrap(context) || count < 0 || (count > 0 && !samples) || threads <= 0) {
        return -1;
    }
    try {
        auto * bridge = static_cast<Bridge *>(context);
        bridge->window_count = 0;
        bridge->trace_truncated = false;
        if (!std::isfinite(timeout_s) || timeout_s <= 0) return -101;
        Decode decode{bridge, std::chrono::steady_clock::now(), timeout_s};
        if (const int status = decode.status()) return status;
        whisper_full_params params = whisper_full_default_params(WHISPER_SAMPLING_GREEDY);
        params.n_threads = threads;
        params.language = "ko";
        params.detect_language = false;
        params.translate = false;
        params.no_context = true;
        params.suppress_nst = true;
        params.initial_prompt = initial_prompt;
        params.carry_initial_prompt = false;
        params.greedy.best_of = 1;
        params.beam_search.beam_size = 1;
        params.temperature = 0.0f;
        params.temperature_inc = 0.0f;
        params.print_realtime = false;
        params.print_progress = false;
        params.print_timestamps = false;
        params.print_special = false;
        params.token_timestamps = false;
        params.vad = false;
        params.audio_ctx = select_audio_ctx(count);
        params.abort_callback = abort_decode;
        params.abort_callback_user_data = &decode;
        params.encoder_begin_callback = [](whisper_context *, whisper_state *, void * data) {
            return !abort_decode(data);
        };
        params.encoder_begin_callback_user_data = &decode;
        Observe observe(bridge);
        const int result = whisper_full(bridge->context, params, samples, count);
        // whisper.cpp may return success after an encoder callback abort. Never
        // expose a partial or stale transcript after cancellation or timeout.
        if (const int status = decode.status()) return status;
        return result;
    } catch (...) {
        return -1;
    }
}

int mb_whisper_trace_count(void * context) {
    if (!context) return 0;
    return static_cast<Bridge *>(context)->window_count;
}

int mb_whisper_trace_truncated(void * context) {
    if (!context) return 0;
    return static_cast<Bridge *>(context)->trace_truncated;
}

int mb_whisper_trace_window(void * context, int index, mb_whisper_window * out) {
    if (!context || !out) return 0;
    const auto * b = static_cast<Bridge *>(context);
    if (index < 0 || index >= b->window_count) return 0;
    *out = b->windows[index];
    return 1;
}

int mb_whisper_segment_count(void * context) {
    whisper_context * ctx = unwrap(context);
    if (!ctx) return 0;
    try {
        return whisper_full_n_segments(ctx);
    } catch (...) {
        return 0;
    }
}

const char * mb_whisper_segment_text(void * context, int index) {
    whisper_context * ctx = unwrap(context);
    if (!ctx || index < 0) return "";
    try {
        if (index >= whisper_full_n_segments(ctx)) return "";
        const char * text = whisper_full_get_segment_text(ctx, index);
        return text ? text : "";
    } catch (...) {
        return "";
    }
}

int64_t mb_whisper_segment_start(void * context, int index) {
    whisper_context * ctx = unwrap(context);
    if (!ctx || index < 0) return 0;
    try {
        if (index >= whisper_full_n_segments(ctx)) return 0;
        return whisper_full_get_segment_t0(ctx, index);
    } catch (...) {
        return 0;
    }
}

int64_t mb_whisper_segment_end(void * context, int index) {
    whisper_context * ctx = unwrap(context);
    if (!ctx || index < 0) return 0;
    try {
        if (index >= whisper_full_n_segments(ctx)) return 0;
        return whisper_full_get_segment_t1(ctx, index);
    } catch (...) {
        return 0;
    }
}

int mb_whisper_model_ftype(void * context) {
    whisper_context * ctx = unwrap(context);
    if (!ctx) return -1;
    try {
        return whisper_model_ftype(ctx);
    } catch (...) {
        return -1;
    }
}

const char * mb_whisper_model_type(void * context) {
    whisper_context * ctx = unwrap(context);
    if (!ctx) return "";
    try {
        const char * readable = whisper_model_type_readable(ctx);
        return readable ? readable : "";
    } catch (...) {
        return "";
    }
}

const char * mb_whisper_system_info() {
    try {
        const char * info = whisper_print_system_info();
        return info ? info : "";
    } catch (...) {
        return "";
    }
}
}
