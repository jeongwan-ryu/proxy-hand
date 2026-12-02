# Raspbot V1 카메라 라인트레이싱 — Yahboom 공식 "12.Autopilot/Autopilot.ipynb" 터미널 이식판.
# 바뀐 점: Jupyter 위젯 제거, np.int -> int, PID.py/YB_Pcb_Car 의 필요한 부분만 이 파일에 포함.
# 주행 로직·PID 값·임계값은 공식 그대로.
#   python3 camera_line_trace.py test   -> 모터 안 돌림. Bias 출력 + ~/camera_line_trace_debug.jpg 저장 (카메라/임계값 확인)
#   python3 camera_line_trace.py        -> 주행. Ctrl+C로 정지
#   python3 camera_line_trace.py check  -> 라인 중심 계산 자체검사
import os, sys, time
import numpy as np
import cv2

BLACK_RATIO = 0.45    # 바닥 밝기의 45%보다 어두우면 검정. 그림자가 잡히면 낮추기, 라인이 안 잡히면 올리기
SERVO_PAN, SERVO_TILT = 5, 160    # 이 로봇 정면=5 (공식 93). TILT 160 = 바닥 쪽으로 숙임
MIN_BLACK = 0.3   # 한 열의 30% 이상이 검정이어야 라인으로 인정. 그림자에 반응하면 올리기
BASE = 50         # 직진 속도 (공식 45, AiHands 무게 때문에 35->50). 출발 못 하면 올리고, 커브에서 놓치면 낮추기
SEARCH = 65       # 라인 놓쳤을 때 제자리 회전 속도 (무게 때문에 50->65). 제자리 회전이 안 되면 올리기
SWEEP_STEP = 0.3  # 좌우 탐색 첫 구간(초). 구간마다 0.3, 0.6, 0.9 ... 로 점점 넓게
SWEEPS = 4        # 좌우 탐색 횟수. 이후엔 한 방향으로 계속 회전
MAX_LINE_W = 200  # 검정 폭이 이보다 넓으면 라인이 아님(바닥 밖/그림자/허공). test 이미지의 라인 폭 보고 조절
ADDR = 0x16

SRC = np.float32([[0, 149], [320, 149], [281, 72], [43, 72]])
DST = np.float32([[0, 240], [320, 240], [320, 0], [0, 0]])
M = cv2.getPerspectiveTransform(SRC, DST)


class PositionalPID:  # 공식 PID.py 그대로
    def __init__(self, P, I, D):
        self.Kp, self.Ki, self.Kd = P, I, D
        self.SystemOutput = self.ResultValueBack = self.PidOutput = self.PIDErrADD = self.ErrBack = 0.0

    def SetStepSignal(self, StepSignal):
        Err = StepSignal - self.SystemOutput
        self.PidOutput = self.Kp * Err + self.Ki * self.PIDErrADD + self.Kd * (Err - self.ErrBack)
        self.PIDErrADD = max(-2500, min(2000, self.PIDErrADD + Err))
        self.ErrBack = Err

    def SetInertiaTime(self, InertiaTime, SampleTime):
        self.SystemOutput = (InertiaTime * self.ResultValueBack + SampleTime * self.PidOutput) / (SampleTime + InertiaTime)
        self.ResultValueBack = self.SystemOutput


class Car:  # YB_Pcb_Car 에서 쓰는 부분만
    def __init__(self):
        try:
            from smbus2 import SMBus
        except ImportError:
            from smbus import SMBus
        self.bus = SMBus(1)

    def Control_Car(self, s1, s2):
        self.bus.write_i2c_block_data(ADDR, 0x01, [int(s1 >= 0), min(abs(int(s1)), 255), int(s2 >= 0), min(abs(int(s2)), 255)])

    def Car_Run(self, s1, s2):
        self.Control_Car(s1, s2)

    def Car_Stop(self):
        self.bus.write_byte_data(ADDR, 0x02, 0x00)

    def Ctrl_Servo(self, id, angle):
        self.bus.write_i2c_block_data(ADDR, 0x03, [id, max(0, min(180, angle))])


def binarize(frame):
    frame = cv2.resize(frame, (320, 240))
    dst = cv2.warpPerspective(frame, M, (320, 240))
    gray = cv2.cvtColor(dst, cv2.COLOR_RGB2GRAY)
    # 공식은 고정값 120 -> 그림자도 검정이 됨. 바닥(밝은 쪽 90% 지점) 대비 상대 밝기로 판정
    floor = np.percentile(gray, 90)
    binary = np.where(gray < floor * BLACK_RATIO, 0, 255).astype(np.uint8)
    return frame, cv2.erode(binary, None, iterations=1)


def lane(binary):
    """검정 라인 왼쪽/오른쪽 끝과 Bias. 공식 계산 그대로."""
    histogram = np.sum(binary[binary.shape[0] // 2:, :], axis=0)
    left_sum = np.sum(histogram[:20])
    right_sum = np.sum(histogram[300:])
    leftx = int(np.argmin(histogram[:320]))
    rightx = 319 - int(np.argmin(histogram[::-1][:320]))
    center = (leftx + rightx) // 2
    rows = binary.shape[0] - binary.shape[0] // 2
    lost = (histogram.min() > 255 * rows * (1 - MIN_BLACK)   # 검정 열이 없음
            or rightx - leftx > MAX_LINE_W)                 # 너무 넓은 검정 = 라인 아님
    return leftx, rightx, 159 - center, left_sum, right_sum, lost


def search_dir(elapsed, first):
    """놓친 뒤 경과 시간 -> 회전 방향. first 쪽부터 좌우로 점점 넓게 훑다가 SWEEPS 후엔 first 쪽으로 계속."""
    other = "R" if first == "L" else "L"
    t = 0.0
    for k in range(1, SWEEPS + 1):
        t += SWEEP_STEP * k
        if elapsed < t:
            return first if k % 2 else other
    return first


def check():
    img = np.full((240, 320), 255, np.uint8)
    img[:, 190:211] = 0                      # 오른쪽에 검정 라인
    l, r, bias, *_ = lane(img)
    assert (l, r) == (190, 210) and bias == 159 - 200, (l, r, bias)
    img = np.full((240, 320), 255, np.uint8)
    img[:, 150:171] = 0                      # 가운데 라인
    assert abs(lane(img)[2]) <= 3 and not lane(img)[5]
    assert lane(np.full((240, 320), 255, np.uint8))[5]          # 전부 흰색 -> 놓침
    noisy = np.full((240, 320), 255, np.uint8); noisy[200:205, 40] = 0
    assert lane(noisy)[5]                                           # 점 몇 개 -> 놓침
    wide = np.full((240, 320), 255, np.uint8); wide[:, :260] = 0
    assert lane(wide)[5]                                            # 화면 대부분 검정 -> 놓침
    f = np.full((480, 640, 3), 200, np.uint8)
    f[:, :250] = 120; f[:, 380:420] = 40      # 넓은 그림자 + 라인
    assert not lane(binarize(f)[1])[5] and lane(binarize(f)[1])[0] > 100   # 그림자 무시, 라인만
    f[:, 380:420] = 200
    assert lane(binarize(f)[1])[5]                                        # 그림자만 -> 놓침
    assert [search_dir(e, "L") for e in (0.1, 0.5, 1.0, 2.0, 5.0)] == ["L", "R", "L", "R", "L"]
    assert search_dir(0.1, "R") == "R" and search_dir(0.5, "R") == "L"
    print("check OK")


def main():
    test = sys.argv[1:] == ["test"]
    car = Car()
    car.Ctrl_Servo(1, SERVO_PAN)
    car.Ctrl_Servo(2, SERVO_TILT)
    # 공식은 USB 카메라(cv2.VideoCapture). 이 로봇은 CSI 카메라(ov5647)라 picamera2 사용
    from picamera2 import Picamera2
    cam = Picamera2()
    cam.configure(cam.create_video_configuration(main={"size": (640, 480), "format": "RGB888"}))
    cam.start()

    pid = PositionalPID(0.5, 0, 1)
    last_dir = None   # 마지막으로 라인이 있던 쪽
    lost_since = None # 라인 놓친 시각
    debug_path = os.path.expanduser("~/camera_line_trace_debug.jpg")
    last_print = 0
    try:
        while True:
            raw = cam.capture_array()   # RGB888 = OpenCV BGR 순서
            frame, binary = binarize(raw)
            leftx, rightx, bias, left_sum, right_sum, lost = lane(binary)

            if lost:
                pid = PositionalPID(0.5, 0, 1)   # 다시 찾았을 때 놓치기 전 값이 남아 계속 꺾는 것 방지
                out = 0
            else:
                pid.SystemOutput = bias
                pid.SetStepSignal(0)
                pid.SetInertiaTime(0.5, 0.2)
                pid.SystemOutput = max(-25, min(25, pid.SystemOutput))
                out = int(pid.SystemOutput)

            if time.time() - last_print > 1:
                last_print = time.time()
                print(f"left={leftx:3d} right={rightx:3d} bias={bias:4d} pid={out:3d}" + ("  LOST" if lost else ""))
                if test:
                    dbg = cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)
                    for x, c in ((159, (255, 0, 255)), (leftx, (0, 255, 0)), (rightx, (0, 255, 0)), ((leftx + rightx) // 2, (255, 0, 0))):
                        cv2.line(dbg, (x, 0), (x, 240), c, 2)
                    cv2.polylines(frame, [SRC.astype(np.int32).reshape(-1, 1, 2)], True, (255, 0, 0), 2)
                    cv2.imwrite(debug_path, np.hstack([frame, dbg]))
            if test:
                continue

            # 공식 주행 로직 기반. 라인 놓침 처리만 변경:
            # 공식은 화면 양 끝 밝기(prev_left/right)로 방향을 추정했는데, 놓친 첫 프레임 뒤 값이 0으로
            # 리셋돼 회전이 한 프레임만 걸리고 멈췄음 -> 마지막으로 라인이 있던 쪽을 기억해 계속 회전
            if lost:
                if last_dir is None:
                    car.Car_Stop()   # 한 번도 라인을 못 봤으면 정지
                else:
                    if lost_since is None:
                        lost_since = time.time()
                    d = search_dir(time.time() - lost_since, last_dir)
                    car.Control_Car(-SEARCH, SEARCH) if d == "L" else car.Control_Car(SEARCH, -SEARCH)
                continue
            lost_since = None
            if bias > 3:
                last_dir = "L"
            elif bias < -3:
                last_dir = "R"

            if bias > 140:
                car.Control_Car(-70, 60)
            elif bias < -140:
                car.Control_Car(60, -70)
            elif abs(bias) > 3:
                car.Control_Car(BASE + out, BASE - out)
            else:
                car.Car_Run(BASE, BASE)
    finally:
        car.Car_Stop()
        cam.stop()


if __name__ == "__main__":
    check() if sys.argv[1:] == ["check"] else main()
