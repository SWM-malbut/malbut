# Malbut Bringup

ROSOrin 실로봇의 **하드웨어·주행 기반과 기능별 ROS 노드를 연결하는 실행 구성 패키지**입니다.
ROS 2 Humble / Jetson Orin NX를 기준으로 제조사 드라이버를 재사용하고,
Nav2와 Malbut 응용 기능을 한 로봇에서 함께 실행합니다.

Bringup은 알고리즘이나 미션 정책을 구현하는 곳이 아닙니다.
**무엇을 실행하고 어떻게 연결할지**는 이 패키지가,
**어떤 기능을 실행·취소할지**는 시스템 관리자가,
**실제로 어떻게 동작할지**는 각 기능 패키지가 담당합니다.

[운영 가이드](README_OPERATIONS.md) · [음성 구성](README_SPEECH.md) ·
[웹 연결](README_WEB.md)

## 실행 구조

`bringup.launch.py`는 선택한 모듈들을 포함하는 통합 진입점입니다.
공통 기반은 `robot.launch.py`에, 응용 기능은 기능별 launch에 둡니다.

```mermaid
flowchart TB
    B["bringup.launch.py"]
    R["robot.launch.py"]
    F["tracking · patrol · autoslam<br/>manual · relocalization"]
    S["speech.launch.py"]
    C["fall · homecam"]
    H["제조사 하드웨어 launch"]
    N["nav2_container"]
    M["시스템 관리자"]
    D["공통 의존성·지도 제공자 관리"]
    O["bringup_connections"]

    B -->|공통 기반| R
    B -->|선택한 기능 launch| F
    B -->|음성| S
    B -->|설정된 연동 launch| C
    R -->|드라이버·센서·TF| H
    R -->|공식 Nav2 컴포넌트| N
    R -->|미션 중재| M
    R -->|기능별 활성·유휴 전환| D
    M -->|현재 미션·준비 요청| D
    D -->|기존 lifecycle 그룹| N
    B -.->|연결 관측| O
```

그림에서 함께 적은 기능도 **각각 독립된 launch 파일**입니다.

| Launch | 소유하는 구성 | 주요 연결 |
| --- | --- | --- |
| [robot](launch/robot.launch.py) | 차체·센서·TF·오도메트리, Nav2, Zone, 시스템 관리자 | 제조사 하드웨어, `/scan_raw`, `/odom` |
| [tracking](launch/tracking.launch.py) | YOLO·사람 ID·RGB-D 위치 추정, LiDAR 보조 추정, 추적 서버 | RGB·Depth·CameraInfo, TF, Nav2 Action |
| [patrol](launch/patrol.launch.py) | 순찰 서버 | 지도·costmap·영상, Nav2 Action |
| [autoslam](launch/autoslam.launch.py) | 탐색 서버·지도 저장 서버·요청 중 SLAM | 지도, Nav2, Bringup의 지도 제공자 인계·복원 서비스 |
| [manual](launch/manual.launch.py) | 수동 입력 adapter·제조사 조이스틱 | `/cmd_vel_teleop`, 관리자, AssistedTeleop |
| [relocalization](launch/relocalization.launch.py) | 위치 보정 Action 서버 | AMCL, LiDAR·지도, Nav2 Spin |
| [speech](launch/speech.launch.py) | STT·TTS, 날씨·키 동기화(혼자 실행하면 Agent도) | 마이크·스피커, 대화 Topic·Action, 관리자 |
| [fall](launch/fall.launch.py) | Pose·Cloud VLM·낙상 확인 이동, 사건 업로더(혼자 실행하면 낙상 규칙 Agent도) | 공통 영상, 감지 설정·동의, 관리자, 클라우드 |
| [agent](launch/agent.launch.py) | Agent: 낙상 규칙(낙상이 시작됐을 때)·대화(음성이 시작됐을 때) | 낙상·음성 모듈 결과, 관리자 |
| [homecam](launch/homecam.launch.py) | 홈캠 미디어 에이전트 | 공통 영상·음성, KVS, 클라우드 |
| [cloud](launch/cloud.launch.py) | 웹 명령·상태 브리지 | 기기 인증, 웹 API, 소유한 Bringup |

### 독립 실행의 의미

- 기능 launch는 외부 Topic·TF·Action의 준비 완료를 **다음 모듈의 시작 조건으로 삼지 않습니다**.
  필요한 상대가 없으면 실제 작업을 수행할 수 없지만, 상대를 기다린다는 이유로 노드 생성부터 막지 않습니다.
- 모델·Python·설정 파일 등 자기 실행에 필요한 로컬 준비는 확인합니다.
  통합 실행의 모듈 설정 오류는 해당 모듈의 실패로 기록하고 나머지 모듈은 실행합니다.
- 노드를 켜는 것과 기능을 요청하는 것은 다릅니다.
  예를 들어 AutoSLAM 서버를 켜도 탐색이나 SLAM Toolbox를 바로 시작하지 않습니다.
- **Launch 하나가 프로세스 하나인 것은 아닙니다.**
  기능 launch에는 여러 프로세스가 들어갈 수 있고, Nav2의 여러 노드는 하나의
  `component_container_isolated` 프로세스에 구성됩니다.

통합 실행은 인식·순찰·AutoSLAM·수동 입력·위치 보정·음성을 기본 포함합니다.
홈캠은 백엔드 환경이, 낙상은 실행 설정 파일이 있을 때 `auto`로 포함됩니다.
모듈 선택과 인자 기본값은 [launch_support.py](malbut_bringup/launch_support.py)에 있습니다.

## 웹과 실행 소유권

`cloud.launch.py`는 **브리지만 켜고 대기**합니다.
웹 연결만으로 센서·응용 노드를 켜거나 이동 미션을 요청하지 않습니다.

```mermaid
sequenceDiagram
    actor Web as 서비스 웹
    participant Cloud as 클라우드 API
    participant Bridge as robot_cloud_sync
    participant Runtime as Bringup 실행
    participant Manager as 시스템 관리자

    Web->>Cloud: Bringup 시작
    Bridge->>Cloud: 명령 가져오기
    Cloud-->>Bridge: 시작 명령
    Bridge->>Runtime: 소유한 프로세스 그룹 시작
    Runtime-->>Bridge: 연결·위치 추정 상태
    Bridge->>Cloud: 상태 보고
    Cloud-->>Web: 실행·준비 표시
    Web->>Cloud: 기능 요청
    Bridge->>Cloud: 명령 가져오기
    Cloud-->>Bridge: 미션 명령
    Bridge->>Manager: ExecuteMission
    Manager-->>Bridge: 피드백·결과
    Bridge->>Cloud: 실행 결과
```

미션의 자원·우선순위·취소 정책은
[시스템 관리자](../malbut_system_manager/README.md)가 담당합니다.
브리지의 Bringup 시작·종료와 로그 파일 소유권은
[web_runtime.py](malbut_bringup/web_runtime.py)에 있습니다.
웹 종료는 자신이 켠 실행을 정리하며, 외부에서 켠 드라이버까지 종료하지 않습니다.

## 지도와 SLAM의 실행 수명

별도 “지도 없는 Nav2”를 만들지 않고 같은 map_server·AMCL·Nav2 구성을 사용합니다.
저장 지도를 지정하지 않으면 [기본 지도](config/default_map.yaml)를 로드합니다.
기본 지도는 **20×20 m, 해상도 0.05 m, 모든 칸이 미확인**이며,
실제 집의 벽이나 절대 위치를 알려 주는 지도는 아닙니다.

```mermaid
stateDiagram-v2
    [*] --> Default
    state "기본 지도 + AMCL" as Default
    state "SLAM Toolbox로 지도 작성" as Mapping
    state "저장 지도 + AMCL" as Saved
    Default --> Mapping: AutoSLAM 요청
    Saved --> Mapping: AutoSLAM 요청
    Mapping --> Default: 기본 지도에서 시작 / SLAM 종료
    Mapping --> Saved: 저장 지도에서 시작 / SLAM 종료
    Default --> Saved: 저장 지도 선택
    Saved --> Saved: 다른 저장 지도 선택
```

- 관리자는 지도/비지도 모드와 지도 유무 실행 제한을 갖지 않습니다.
  기존 미션 전달·자원 중재·취소·결과 전달만 유지합니다.
- Bringup의 [runtime_control.py](malbut_bringup/runtime_control.py)가 지도 제공자와
  기능별 고정 의존성을 관리합니다. SLAM과 AMCL의 `map→odom`·`/map`은 겹치지 않습니다.
- AutoSLAM Action이 SLAM 프로세스를 시작하고 완료·취소·실패 때 종료를 확인합니다.
  이후 이전에 사용하던 지도·AMCL을 복원합니다. 만든 지도는 목록에서 선택합니다.
- 일반 유휴 전환은 Nav2 주행·경로 계획 그룹의 `PAUSE → RESUME`입니다.
  map_server·AMCL은 활성 상태를 유지하고, 새 지도 선택·SLAM 인계 때만 cleanup합니다.
- Nav2는 같은 isolated executor 구성의 종료 보완 진입점으로 실행합니다.
  이미 끝난 executor를 다시 기다리지 않으며, 별도 상주 프로세스는 추가하지 않습니다.
  SLAM도 upstream 동기식 매퍼를 그대로 사용하되 큐 파괴 전에 작업 스레드를 정리합니다.
- Bringup 준비 표시는 유휴 상태의 costmap·인식 결과 발행을 요구하지 않습니다.
  노드·Action 연결과 의존성 준비 신호만 확인합니다.
- 마지막으로 불러온 저장 지도 경로는 로봇에 기억합니다. 다음 시작 시
  `map` 인자 → 마지막 선택 지도 → 기본 미확인 지도 순으로 사용합니다.
  웹 선택과 CLI 선택 모두 같으며, AutoSLAM이 만든 지도를 자동 선택하지는 않습니다.
- 기능의 Goal 전달 전에 의존성 준비를 확인합니다. 준비 중 취소된 요청은 전달하지 않습니다.
  취소 중에는 의존성을 유지하고, 하위 종료가 확인된 후 유휴로 돌아갑니다.
- 웹 경로 미리보기도 기존 `ExecuteMission`으로 경로 계산을 요청합니다.
  주행 그룹은 깨우지 않고 계획 그룹만 사용하며, 결과·취소 후 다시 유휴로 돌아갑니다.
- 시스템 관리자·Agent·VLM은 유휴 제어 대상이 아닙니다.
  공용 카메라·LiDAR 드라이버·odom·TF도 계속 실행합니다.
- 추적용 YOLO·ID 연결·RGB-D 위치 추정·LiDAR 전처리는 추적 요청 때만 입력을 받습니다.
  입력 처리는 Nav2가 깨어나는 동안 준비하며, 양쪽 준비가 확인된 뒤 추적 Goal을 전달합니다.
  프로세스·모델·ID 갤러리는 유지하고, 유휴 전환 때 영상 동기화 큐만 비웁니다.
- 순찰의 RGB·costmap·TF 연결은 유지해 실행 중 구독 해제에 따른 executor 오류를 방지합니다.
  최신 영상·costmap이 준비된 후 Goal을 전달하며, 완료·취소 후 영상·스캔 버퍼를 비웁니다.
  부분 갱신을 이어받는 최신 costmap 한 개와 TF는 유지합니다.
  일반 카메라 영상·별도 낙상 Pose/VLM 경로는 이 전환과 무관합니다.
- 같은 미션 목록의 반복 수신은 전환을 반복하지 않습니다.
  새 준비 요청은 Nav2 관리자의 활성 표시와 각 노드의 lifecycle 상태를 함께 확인합니다.
  초기화·TF 갱신용 타이머는 유지하되 정상 유휴에서는 lifecycle 조회를 반복하지 않습니다.
  지도 제공자 전환·수동 복구 완료 시에도 실제 상태를 다시 맞춥니다.
- 읽기 전용 상태 조회 실패는 다음 검사에서 재시도합니다. 변경 요청은 응답이 늦어도
  중복 전송하지 않으며, 보관한 원래 응답이 확인된 뒤 상태를 다시 검사합니다.
  위치 복원 Action도 늦은 접수 후에는 취소·최종 결과를 확인해 중복 회전을 막습니다.
- 인식 입력 정지 실패는 해당 그룹의 오류로 기록합니다. 기존 소비자의 정지가 확인될
  때까지 사용하던 Nav2를 유지하지만, 무관한 기능의 준비 성공을 막지는 않습니다.
  상태 발행 실패도 지도·의존성 상태를 되돌리지 않고 최신 표시를 다시 발행합니다.
- 추적 follower의 TF·전역 costmap 구독은 추적 Action 실행 중에만 유지하며,
  취소한 Nav2 동작의 종료를 확인한 뒤 해제합니다.
- AutoSLAM·위치 보정은 지도·스캔·TF 연결을 유지합니다.
  지도 처리와 위치 보정 계산만 각 Action 실행 중에 수행합니다.
  마지막 위치 저장을 위한 AMCL pose 수신은 유지합니다.
- 추적용 LiDAR 전처리의 TF도 입력과 함께 쉬며, RGB-D 위치 추정은
  출력 좌표 변환이 필요할 때만 TF를 받습니다.
- 기존 수동 복구 중에는 lifecycle 제어를 양보합니다. 복구 종료 후 실제 그룹
  상태를 한 번 읽어 맞추며, 자동 복구나 별도 재시작 정책은 추가하지 않습니다.

| 구성 | 활성화 조건 |
| --- | --- |
| map_server·AMCL | 평소 활성 유지, AutoSLAM 실행 중에만 SLAM으로 제공자 교체 |
| controller·behavior·teleop·velocity smoother·collision monitor | 주행·추적·순찰·위치 보정 회전·AutoSLAM |
| planner·BT navigator·path smoother·waypoint follower | 전역 경로를 쓰는 기능 |
| Zone mask·filter info | 가벼운 이벤트형 공급자, 활성 유지 |
| 추적 YOLO·ID 연결·RGB-D·LiDAR 전처리 | `follow_person`의 실행·취소 처리 중 |
| 순찰 RGB·costmap 수신 | `patrol`의 준비·실행·취소 처리 중 |
| SLAM Toolbox | AutoSLAM Action 실행 중 |

| 인터페이스 | 역할 |
| --- | --- |
| `/malbut/runtime/prepare/<기능>` | 하위 요청 전달 전 의존성 준비 |
| `/malbut/runtime/state` | 의존 그룹 활성 상태·준비 오류·웹 준비 표시 |
| 각 처리 노드의 `~/set_processing` | 표준 `SetBool`; 모델/프로세스 유지, 입력 구독 재개·해제 |
| `/malbut/localization/start_mapping` | AMCL·기존 지도에서 SLAM으로 제공자 인계 |
| `/malbut/localization/mapping_ready` | SLAM 지도·TF 준비 후 전역 주행 활성화 |
| `/malbut/localization/stop_mapping` | SLAM 종료 후 이전 지도·AMCL 복원 |
| `/malbut/localization/load_map` | 선택 지도 로드. 자동 위치 보정 없음 |
| `/malbut/localization/state` | 실제 지도 제공자·지도·결과; 기존 웹 필드 호환 |

세부 전환 조건은 [위치 추정 운영 안내](README_OPERATIONS.md#위치-추정-전환),
탐색 알고리즘은 [AutoSLAM](../malbut_autoslam/README.md),
위치 보정은 [Relocalization](../malbut_relocalization/README.md)에 있습니다.

## Nav2와 주행 입력

공식 Nav2 컴포넌트를 [nav2_stack.py](malbut_bringup/nav2_stack.py)에서 구성합니다.
제조사 navigation launch를 중복 포함하지 않습니다.
Malbut의 추가 배선은 **수동 조작용 별도 behavior 서버**, **Zone 필터**,
**위치 보정 회전을 지원하는 lifecycle 순서**입니다.

```mermaid
flowchart LR
    D["DWB Controller"] -->|cmd_vel_nav| V["Velocity Smoother"]
    V -->|cmd_vel| R["제조사 차체 드라이버"]
    B["Spin · BackUp"] -->|cmd_vel| R
    I["수동 입력"] -->|cmd_vel_teleop| T["AssistedTeleop"]
    T -->|cmd_vel_pre_collision| C["Collision Monitor"]
    C -->|cmd_vel| R
    L["LiDAR"] -.->|costmap| D
    L -.->|costmap| T
    L -.->|scan| C
```

자율 주행의 충돌 회피는 DWB·costmap이 맡습니다.
Collision Monitor는 **수동 조작 경로에만** 연결됩니다.

| 구성 | 현재 설계 |
| --- | --- |
| 지도·위치 추정 | map_server·AMCL, 지도 작성 중에는 SLAM Toolbox |
| 경로·제어 | Navfn planner, DWB controller, velocity smoother |
| 장애물 | Local·Global costmap 모두 LiDAR 기반 |
| 차체 외곽 | 0.277×0.212 m 직사각형 footprint |
| Zone | 지도별 금지·우회 권장 구역을 keepout 마스크로 적용. 금지 구역만 막고, 둘레 20 cm 마진은 우회 권장 비용(지나갈 수 있음) |
| Depth | 사람 위치 추정에 사용. Depth costmap·원본 점군 구독은 기본 제외 |

주행 파라미터는 [nav2_params.yaml](config/nav2_params.yaml),
SLAM 파라미터는 [slam_toolbox.yaml](config/slam_toolbox.yaml)에 있습니다.
Depth costmap 제외 근거는 [영상·점군 운영 안내](README_OPERATIONS.md#depth-costmap을-쓰지-않는-이유),
주행 설정 세부사항은 [주행 운영 안내](README_OPERATIONS.md#주행-설정장애물-입력)에 보존했습니다.

## 영상·음성·낙상 연결

카메라는 공통 하드웨어가 한 번 실행하고, 추적·낙상·홈캠이 같은 Topic을 구독합니다.

소유자가 보호자 웹에서 시연 화면을 열면 cloud bridge가 20초짜리 세션을 전달합니다.
시연 화면은 사람 추적이 발행하는 `/yolo/detections`의 박스와 클래스명을 그대로 표시합니다.
`demo_overlay`는 Pose 관측이나 객체 박스가 들어올 때만 RGB를 구독합니다. 기본 0.4초 뒤에
영상을 내보내되, Pose가 늦으면 프레임을 받은 시점부터 최대 1초까지 같은 촬영 시각의 관측을 기다립니다.
관측이 없으면 이전 골격을 덧씌우지 않습니다. 웹에서 낙상 감지를 꺼도 시청 중에는 기존 Pose 모델로
영상에 골격과 인원수를 표시하며, 이 결과로 낙상을 신고하거나 해제하지 않습니다. 시연 세션이 끝나면
이미지 구독을 해제하고, 홈캠 송출기는 주석 영상이 1초간 없으면 원본 RGB를 사용합니다.
STT와 홈캠이 XFM 마이크 0번을 함께 쓰는 통합 구성에서는 PulseAudio 입력 공유를 적용합니다.

| 설정 | 적용 범위 | 목적 |
| --- | --- | --- |
| [카메라 DDS XML](config/fastdds_camera.xml) | 제조사 하드웨어 그룹과 시연 RGB 송출 프로세스 | SHM 8 MiB, UDPv4 유지 |
| [Nav2 DDS XML](config/fastdds_nav2.xml) | `nav2_container` 프로세스 | `send_buffers.dynamic=true` |
| [마이크 입력 공유](malbut_bringup/speech_audio.py) | STT·홈캠 | 같은 입력을 두 소비자에게 전달 |
| 낙상 전용 Python | Pose 노드 | 준비된 ONNX Runtime에서 `auto`로 CUDA 우선 선택 |
| 낙상 실행 ID 묶음 | 홈캠·Agent 낙상 규칙·VLM·Pose | 같은 실행 회차의 설정·상태 연결 |

DDS 설정은 위 범위에만 적용하며 다른 모듈의 QoS·발행 주기를 함께 바꾸지 않습니다.
외부에서 이미 실행한 카메라에는 Bringup의 환경 설정이 적용되지 않습니다.

낙상 노드 실행과 감지·클라우드 전송 허용은 별개입니다.
실제 감지는 카메라·감지 설정·낙상 규칙 연결을, 클라우드 분석은 전송 동의도 확인합니다.
사건 업로더는 별도 CLI 프로세스로 로컬 기록과 클립 메타데이터를 전송하며,
KVS 영상 녹화 자체를 대신하지 않습니다.
설정 연결은 [fall_setup.py](malbut_bringup/fall_setup.py), 전체 조건은
[낙상 운영 안내](README_OPERATIONS.md#cloud-vlm-자동-실행)에 있습니다.

사람 인식 원본은 OSNet 백엔드를 지원합니다.
다만 현재 **실기기 적용본은 외형 특징 계산을 생략하고 박스·이동 기반 ID 추적을 유지**합니다.
launch 인자에 OSNet 모델이 있다고 해서 실기기에서 외형 재식별이 활성화된 것은 아닙니다.

## 연결 상태와 준비 표시

통합 launch의 `bringup_connections`는 1초 주기로 선택한 구성의 연결을 관측합니다.

| 관측 대상 | 확인 방법 |
| --- | --- |
| 응용 노드 초기화·응답 | `get_parameters` 서비스 응답 |
| Nav2 활성 상태 | lifecycle `get_state` 응답 |
| 기능 서버 | Action 연결 |
| 입력 Topic | 발행자 존재 |
| 음성 | `/malbut/speech/status` |

결과는 `/malbut/bringup/status`와 `/malbut/bringup/progress`로 보내고,
웹은 연결 수·대기 항목·준비 완료를 표시합니다.
이 관측기는 **모듈 시작 순서를 통제하거나 미션을 차단하는 게이트가 아닙니다**.
구현은 [readiness.py](malbut_bringup/readiness.py)에 있습니다.

현재 범위도 구분합니다.

- 연결 확인은 센서 값·TF 시각·위치 정확도 검증을 대신하지 않습니다.
- 순찰 프로세스가 종료되면 launch가 5초 뒤 노드만 재시작합니다. 진행 중이던 순찰은 재실행하지 않습니다.
  기존 단계형 Recovery는 새 모듈 구성에서 지원하지 않습니다.
- Launch 종료만으로 모터 정지가 보장되지는 않습니다. 이동 취소·정지와 실제 차체 반응은 별도 확인이 필요합니다.

실기기 적용본은 통합 launch에서 [자원 기록기](../malbut_test/malbut_resource_monitor/README.md)를
모듈보다 먼저 시작합니다. 기록기 실패가 로봇 기능 실행을 막지는 않습니다.

## 코드와 문서 안내

| 위치 | 내용 |
| --- | --- |
| [launch/](launch) | 통합·공통 기반·기능별 실행 구성 |
| [launch_support.py](malbut_bringup/launch_support.py) | 공통 인자·scoped include·모듈 설정 오류 처리 |
| [nav2_stack.py](malbut_bringup/nav2_stack.py) | Nav2 컴포넌트·remapping·lifecycle 구성 |
| [web_runtime.py](malbut_bringup/web_runtime.py) · [cloud_sync.py](malbut_bringup/cloud_sync.py) | 웹 명령·실행 소유권·상태 연결 |
| [config/](config) | Nav2·SLAM·기본 지도·DDS 설정 |
| [운영 가이드](README_OPERATIONS.md) | 최초 준비, 실행 명령, 인자, 주행·지도·Zone 설정 |
| [음성 가이드](README_SPEECH.md) | STT·Agent·TTS 준비와 연결 |
| [웹 가이드](README_WEB.md) · [실기기 클라우드 연결](../malbut_test/README_CLOUD.md) | 서비스 웹·기기 인증·LAN 테스트 패널 |

일반 Bringup 실행은 Gazebo·시나리오를 시작하지 않습니다.
실기기 적용본의 배치·빌드 방식은 [배포 구성](../malbut_test/README.md)에 있습니다.

## 금지구역·좁은 통로·AMCL 시뮬레이션 검증

[검증 스크립트](test/keepout_navigation_sim.py)는 합성 지도에서 Gazebo Fortress의
차체 물리·라이다·카메라와 로봇용 Nav2 설정을 연결합니다. 실기기에 배포하지 않았습니다.

- 전역·지역 costmap의 keepout 필터 뒤에 inflation을 적용합니다. 반경 30cm는
  비용 그라데이션이며, 패딩된 차체가 들어갈 수 있는 통로는 통행할 수 있습니다.
- 진행 판정은 10cm/10초, 순찰용 FollowPath는 RotationShim + DWB 예측 1.5초,
  GridBased는 SmacPlanner2D를 사용합니다. 사람 추종용 제어기·플래너는 유지합니다.
- AMCL은 `likelihood_field_prob`, 120 beam, `sigma_hit=0.05`,
  `z_hit/z_rand=0.95/0.05`, 갱신 간격 5cm/0.1rad를 사용합니다.
- 차체·패딩, 속도 제한 0.2m/s·0.5rad/s, Omni 이동 모델과 odom 잡음은 유지합니다.

`CheckedRotationShimController`는 Humble 기본 shim이 종료 각도 앞에서 생략하던
회전 충돌 검사를 보완합니다. 양방향 회전의 현재 위치부터 종료 각도·마지막 제어 주기까지
검사하고, 충돌 시 DWB의 충돌 검사된 명령으로 전환합니다. 차단 시험은 첫 계획의
`no valid path` 거부와 오류·이동·침범 부재를 모두 요구하며, 경로가 생기면 주행 전에 실패합니다.

### 최종 결과

2026-10-26, 회전 충돌 검사·차단 판정 보완 후 최종 빌드로 재검증한 결과입니다.

| 시험 | 결과 |
| --- | --- |
| 기본 금지구역 왕복 | 완료, 오류·경계 침범 0회, 라이다 전용 장애물 lethal 비용 유지 |
| 20cm 실제 벽 / 양쪽 금지구역 | 두 경우 모두 경로 거부, 진입·차체 침범 없음 |
| 40/50cm 실제 벽 / 혼합 통로 | 4조건 모두 왕복 완료, 오류·경계 침범 0회 |
| 40cm 실제 벽 / 혼합 + AMCL | 모두 왕복, 최대 위치 오차 7.41 / 5.21cm, 오류·침범 0회 |
| 지도에 없는 라이다 장애물 + AMCL | 회피·왕복, 최대 위치 오차 5.91cm, 오류·침범 0회 |
| 60cm 혼합 통로 전체 순찰, 단독 실행 | 두 방 관측 100%, RGB-D·라이다 10세트, 오류·경계 침범 0회 |
| 전체 순찰 AMCL 최대 위치 오차 | 7.09cm (기준 <10cm) |
| 전체 순찰 실제 복귀 오차 | 13.1cm (기준 <25cm) |

Bringup 전체 Python 테스트: **767 passed, 9 skipped**. 회전 충돌·플러그인 로딩 C++ 테스트: **9 passed**.
건너뛴 시뮬레이션은 별도 12조건 실행으로 모두 통과했고, 전체 순찰 단독 재실행도 통과했습니다.
병렬 순찰 2회는 깊이 프레임이 각각 7/10·8/10개만 동기화되어, 표의 전체 순찰 수치는
사진·등록 깊이·라이다 모두 10/10개 저장한 단독 실행을 기준으로 기재했습니다.

`success`는 Action 완료, `validation_passed`는 오류·경계 침범·위치 오차의 독립 판정입니다.
AMCL은 측정 시각에 보간한 Gazebo 실제 좌표와 비교하며 최대 방향 오차도 0.15rad 미만이어야 합니다.
경계 침범은 odom 표본의 패딩된 footprint와 형상 교차로 검사하며 3D 접촉 센서 판정은 아닙니다.
외부 AI 분석·재관측은 연결하지 않고 기본 120초 분석 대기 후 복귀했습니다.
합성 지도에서 시험한 결과이며 과거 실기 정지 원인을 단독으로 확정하지 않습니다.

### 재현

ROS 2 Humble, Nav2 1.1.20, Bringup 빌드 의존성, Gazebo Fortress와
ROS–Gazebo bridge(`ros-humble-ros-gz-image` 포함)가 필요합니다.
저장소 루트에서 실행합니다. 혼합 통로는 실제 벽과 금지구역으로 구성됩니다.

```bash
source /opt/ros/humble/setup.bash
colcon --log-base /tmp/malbut-navigation-check/log build \
  --base-paths malbut_description malbut_gazebo malbut_gazebo_plugins \
    malbut_interfaces malbut_autonomy/malbut_patrol malbut_bringup \
  --build-base /tmp/malbut-navigation-check/build \
  --install-base /tmp/malbut-navigation-check/install --symlink-install
source /tmp/malbut-navigation-check/install/setup.bash
export PYTHONPATH="$PWD/malbut_bringup:$PYTHONPATH"

# 회전 충돌과 플러그인 로딩 회귀
ctest --test-dir /tmp/malbut-navigation-check/build/malbut_bringup \
  -R test_checked_rotation_shim --output-on-failure

# 기본 왕복, 미등록 장애물+AMCL, 20cm 차단, 40/50cm 왕복
MALBUT_KEEPOUT_SIM_TEST=1 MALBUT_CORRIDOR_SIM_TEST=1 \
  python3 -m pytest -q malbut_bringup/test/test_nav2_config.py \
    malbut_bringup/test/test_zones.py malbut_bringup/test/test_quality.py \
    malbut_bringup/test/test_sim_pose_error.py malbut_bringup/test/test_sim_blocked_result.py \
    malbut_bringup/test/test_keepout_navigation_sim.py

# 40cm 통로의 AMCL 왕복
for barriers in physical mixed; do
  python3 malbut_bringup/test/keepout_navigation_sim.py \
    --scenario corridor --width .4 --barriers "$barriers" --amcl \
    --output "/tmp/corridor-amcl-$barriers"
done

# 실제 /patrol Action: 두 방 관측·촬영·분석 대기·시작점 복귀, 2회
for run in 1 2; do
  python3 malbut_bringup/test/keepout_navigation_sim.py \
    --scenario patrol --width .6 --barriers mixed --timeout 900 \
    --output "/tmp/patrol-amcl-$run"
done
```

검증은 loopback DDS domain 74와 실행마다 별도 Gazebo partition을 사용합니다.
동시 실행은 `--domain`으로 사용하지 않는 70–100 범위의 domain을 지정합니다.
출력 경로는 새 디렉터리여야 합니다. 상세 `results.json`·비용 지도·로그는 실행 출력에만
보관하고 저장소에 추가하지 않습니다. 전체 순찰 pytest는 `MALBUT_PATROL_SIM_TEST=1`로 선택합니다.
