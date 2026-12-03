"""작업차 서비스 시험 (파이·Raspbot·micro:bit 없이).

앞부분: CarCore·LineTracker에 시각과 센서 값을 직접 넣어 규칙을 봄 (인터페이스 정의 4.4, 시스템 설계 10장).
끝부분: Service를 실제 TCP/UDP로 띄우고 가짜 관제·가짜 선 센서·가짜 micro:bit로 한 바퀴.
"""

import copy
import time

import pytest

from pi.car_service.main import STOP, CarCore, Service
from shared import config
from shared import messages as m
from tests.fakes.fake_control import FakeControl
from tests.fakes.fake_line import CENTER, NOTHING, STOPLINE, FakeLine, route
from tests.fakes.fake_serial import FakeSerial

CAR = dict(config.load_car(require_tuned=False), speed_normal=100, speed_slow=50, turn_small=20, turn_big=60)
MP = config.load_map()
TIMING = config.load_network()["timing"]
CTL = m.Sender()
DT = 0.02   # 센서 50Hz


def make_core(car=CAR, mp=MP, log=None):
    return CarCore(car, mp, TIMING, m.Sender(clock=lambda: 1000.0), log or (lambda type_, **f: None))


def cmd(core, name, now=0.0, car=1, **fields):
    core.handle(CTL.make(m.car_topic(car, name), **fields), now)
    return core.take_outbox()


def names(msgs):
    return [x["topic"].split("/")[1] for x in msgs]


def drive(core, readings, t):
    """센서 값마다 tick. (끝난 시각, 바퀴 값들, 보낸 메시지)."""
    motors, out = [], []
    for r in readings:
        motors.append(core.tick(r, t))
        out += core.take_outbox()
        t += DT
    return t, motors, out


def at_wait(core):
    out = cmd(core, m.SET_STATION, station="wait_1")
    assert core.state == "arrived" and "arrived" in names(out)


# 대기 1 → 보관함 2번 칸: 출발한 정지선은 안 셈, 1번 정지선 지남, 2번 정지선 시작에서 멈춤
TO_STORAGE_2 = route((STOPLINE, 3), (CENTER, 5),      # 대기 정거장 선 위에서 출발
                     (STOPLINE, 3), (CENTER, 5),      # 1번 (storage_1) 지남 → 그 뒤 느린 속도
                     (STOPLINE, 2))                   # 2번 시작 2번 읽힘 → 도착


# --- 상태와 명령 (4.4) -----------------------------------------------------------

def test_starts_idle_and_status_is_valid():
    core = make_core()
    core.tick(None, 0.0)
    st = core.take_outbox()[0]
    assert st["state"] == "idle" and st["station"] is None and st["serial_ok"] is False


@pytest.mark.parametrize("name, fields", [(m.GOTO, {"station": "storage_1"}), (m.RESUME, {})])
def test_idle_rejects(name, fields):
    core = make_core()
    out = cmd(core, name, **fields)
    assert names(out) == ["reject"] and out[0]["state"] == "idle"


def test_hand_dropped_silently_unless_arrived():
    core = make_core()
    assert cmd(core, m.HAND, angles=[90] * 6, ms=33) == []
    assert core.hand is None
    at_wait(core)
    cmd(core, m.HAND, angles=[1] * 6, ms=33)
    cmd(core, m.HAND, angles=[2] * 6, ms=33)
    assert core.take_hand() == ([2] * 6, 33)          # 가장 최근 것만
    assert core.take_hand() is None


def test_station_of_other_loop_or_other_car_rejected():
    core = make_core()
    at_wait(core)
    assert names(cmd(core, m.GOTO, station="meter")) == ["reject"]
    assert names(cmd(core, m.GOTO, station="storage_1", car=2)) == ["reject"]


def test_goto_same_station_arrives_without_moving():
    core = make_core()
    at_wait(core)
    out = cmd(core, m.GOTO, station="wait_1")
    assert "arrived" in names(out) and core.state == "arrived"


def test_goto_counts_stoplines_slows_and_stops_at_start():
    core = make_core()
    at_wait(core)
    out = cmd(core, m.GOTO, station="storage_2")
    assert core.state == "driving" and out[-1]["moving_to"] == "storage_2"
    t, motors, out = drive(core, TO_STORAGE_2, 0.0)
    assert core.state == "arrived" and core.station == "storage_2"
    assert {"topic": "car1/arrived", "station": "storage_2"}.items() <= [x for x in out if "arrived" in x["topic"]][0].items()
    assert motors[0] == (100, 100)                     # 보통 속도
    assert motors[-3] == (50, 50)                      # 목표 앞 구간은 느린 속도
    assert motors[-1] == STOP
    assert len(TO_STORAGE_2) == len(motors)


def test_wraps_around_loop():
    core = make_core()
    cmd(core, m.SET_STATION, station="cock")          # 5번 → 대기 0번 (= 6): 정지선 1개
    cmd(core, m.GOTO, station="wait_1")
    drive(core, route((STOPLINE, 3), (CENTER, 5), (STOPLINE, 2)), 0.0)
    assert core.station == "wait_1" and core.state == "arrived"


def test_invert_sensors():
    core = make_core(car=dict(CAR, invert_sensors=True))
    at_wait(core)
    cmd(core, m.GOTO, station="storage_1")
    inverted = [tuple(1 - v for v in r) for r in route((STOPLINE, 3), (CENTER, 5), (STOPLINE, 2))]
    drive(core, inverted, 0.0)
    assert core.station == "storage_1"


def test_follow_turns_toward_line():
    core = make_core()
    at_wait(core)
    cmd(core, m.GOTO, station="storage_3")
    _, motors, _ = drive(core, route((STOPLINE, 3), (CENTER, 3), ((0, 1, 0, 0), 1), ((0, 0, 1, 0), 1),
                                     ((1, 0, 0, 0), 1), ((0, 0, 0, 1), 1)), 0.0)
    assert motors[-4:] == [(80, 100), (100, 80), (40, 100), (100, 40)]


def test_big_turn_reverses_inner_wheel_when_turn_big_exceeds_speed():
    """turn_big > 속도면 안쪽 바퀴가 음수(뒤로) = 제자리 회전 (시스템 설계 10.1). 조금 꺾을 때는 0 아래로 안 감."""
    core = make_core(car=dict(CAR, turn_big=150, turn_small=120))
    at_wait(core)
    cmd(core, m.GOTO, station="storage_3")
    _, motors, _ = drive(core, route((STOPLINE, 3), (CENTER, 3), ((1, 1, 0, 0), 1), ((0, 0, 0, 1), 1),
                                     ((0, 1, 0, 0), 1), (NOTHING, 1)), 0.0)
    assert motors[-4:] == [(-50, 100), (100, -50), (0, 100), (-50, 100)]  # 선 없음: 왼쪽에서 사라짐 → 왼쪽으로 크게


def test_lost_line_turns_hard_toward_last_seen_side():
    """선이 센서 사이에 숨으면(0000) 마지막으로 본 쪽으로 turn_big만큼 꺾음 (10.1). 가운데에서 사라지면 하던 대로."""
    core = make_core()
    at_wait(core)
    cmd(core, m.GOTO, station="storage_3")
    _, motors, _ = drive(core, route((STOPLINE, 3), (CENTER, 3), ((0, 0, 1, 0), 1), (NOTHING, 2),
                                     ((0, 1, 1, 0), 1), (NOTHING, 1)), 0.0)
    assert motors[-5:] == [(100, 80), (100, 40), (100, 40), (100, 100), (100, 100)]


def test_big_turn_boosts_outer_wheel_and_holds_turn():
    """크게 꺾을 때 바깥 바퀴 = 속도 + turn_big_boost. 크게 꺾은 직후 turn_hold_s 안에는 가운데(0110)여도
    그쪽으로 조금 꺾고, 지나면 곧게 (10.1). 선 없음도 크게 꺾기와 같은 값."""
    core = make_core(car=dict(CAR, turn_big_boost=20, turn_hold_s=0.05))
    at_wait(core)
    cmd(core, m.GOTO, station="storage_3")
    _, motors, _ = drive(core, route((STOPLINE, 3), (CENTER, 3), ((1, 0, 0, 0), 1), (CENTER, 4),
                                     ((0, 0, 0, 1), 1), (CENTER, 1), ((0, 0, 1, 0), 1), (NOTHING, 1)), 0.0)
    assert motors[-9:] == [(40, 120),                                      # 1000: 크게 왼쪽
                           (80, 100), (80, 100), (100, 100), (100, 100),   # 가운데: 0.05초 동안만 조금 왼쪽
                           (120, 40),                                      # 0001: 크게 오른쪽
                           (100, 80),                                      # 가운데: 조금 오른쪽 유지
                           (100, 80),                                      # 0010: 조금 오른쪽
                           (120, 40)]                                      # 선 없음: 오른쪽으로 크게


class _FakeBus:
    def __init__(self, bus: int) -> None:
        self.writes = []

    def write_i2c_block_data(self, addr, reg, data):
        self.writes.append((addr, reg, list(data)))


def test_raspbot_drive_sends_direction_per_wheel(monkeypatch):
    """음수 바퀴 값 → 방향 0(뒤) + 크기. 범위 밖은 ±255로 자름."""
    import sys
    import types
    gpio = types.SimpleNamespace(BOARD=10, IN=1, setwarnings=lambda *a: None, setmode=lambda *a: None,
                                 setup=lambda *a: None, input=lambda pin: 0)
    rpi = types.ModuleType("RPi")
    rpi.GPIO = gpio
    monkeypatch.setitem(sys.modules, "RPi", rpi)
    monkeypatch.setitem(sys.modules, "RPi.GPIO", gpio)
    monkeypatch.setitem(sys.modules, "smbus", types.SimpleNamespace(SMBus=_FakeBus))
    from pi.car_service.hardware import MOTOR_ADDR, REG_RUN, REG_STOP, RaspbotHW
    hw = RaspbotHW()
    hw.drive(-55, 55)
    hw.drive(300, -300)
    hw.drive(0, 0)
    assert hw._bus.writes[1:] == [(MOTOR_ADDR, REG_RUN, [0, 55, 1, 55]),
                                  (MOTOR_ADDR, REG_RUN, [1, 255, 0, 255]),
                                  (MOTOR_ADDR, REG_STOP, [0])]


# --- 정지, 다시 가기 (6.2) -------------------------------------------------------

def test_stop_at_station_then_resume_returns_to_arrived():
    core = make_core()
    at_wait(core)
    cmd(core, m.STOP, reason="space")
    assert core.state == "stopped"
    cmd(core, m.RESUME)
    assert core.state == "arrived"


def test_stop_between_stations_then_goto_keeps_counting():
    core = make_core()
    at_wait(core)
    cmd(core, m.GOTO, station="storage_2")
    t, _, _ = drive(core, route((STOPLINE, 3), (CENTER, 5), (STOPLINE, 3), (CENTER, 3)), 0.0)  # 1번 지남
    cmd(core, m.STOP, now=t)
    assert core.tick(CENTER, t) == STOP
    cmd(core, m.RESUME, now=t)
    assert core.state == "stopped"                      # 정거장 사이: 그대로
    cmd(core, m.GOTO, now=t, station="storage_2")
    drive(core, route((CENTER, 3), (STOPLINE, 2)), t)   # 다음 정지선이 2번
    assert core.state == "arrived" and core.station == "storage_2"


# --- 안전 멈춤 (SR-38) --------------------------------------------------------------

def test_heartbeat_lost_stops_and_reports_after_link_returns():
    core = make_core()
    at_wait(core)
    cmd(core, m.HEARTBEAT, now=0.0)
    cmd(core, m.GOTO, now=0.0, station="storage_1")
    assert core.tick(STOPLINE, 0.5) != STOP
    assert core.tick(CENTER, 1.01) == STOP              # 1초 넘게 heartbeat 없음
    assert core.state == "stopped"
    out = core.take_outbox()
    assert "error" not in names(out)                    # 끊긴 동안에는 못 보냄
    out = cmd(core, m.HEARTBEAT, now=2.0)
    assert out[0]["code"] == "link_lost"
    assert core.tick(CENTER, 2.02) == STOP              # 연결이 돌아와도 스스로 안 움직임


def test_line_lost_after_search_time():
    core = make_core()
    at_wait(core)
    cmd(core, m.GOTO, station="storage_1")
    t, motors, out = drive(core, route((STOPLINE, 3), (CENTER, 3), ((0, 1, 0, 0), 1), (NOTHING, 30)), 0.0)
    assert motors[6] == (30, 50)                        # 선이 조금 왼쪽: 조금 꺾음 (목표 앞이라 느린 속도)
    assert motors[7] == (-10, 50)                       # 선 없음: 마지막으로 본 왼쪽으로 크게 돌며 찾음 (10.1)
    assert core.state == "error" and motors[-1] == STOP
    assert [x["code"] for x in out if x["topic"].endswith("error")] == ["line_lost"]


def test_line_missed_when_segment_too_long():
    raw = copy.deepcopy(MP.raw)
    for s in raw["stations"]:
        s["segment_s"] = 1.0
    core = make_core(mp=config.MapConfig(raw))
    at_wait(core)
    cmd(core, m.GOTO, station="storage_2")
    t, _, out = drive(core, route((STOPLINE, 3), (CENTER, 74)), 0.0)    # 1.0 × 1.5 = 1.5초 안 넘음
    assert core.state == "driving"
    t, _, out = drive(core, route((CENTER, 5)), t)
    assert core.state == "error"
    assert [x["code"] for x in out if x["topic"].endswith("error")] == ["line_missed"]


def test_line_check_off_when_segment_zero():
    """자기 고리(분주)에 segment_s가 0인 정거장이 있으면 끔. 다른 고리(측정)의 0은 안 봄 (인터페이스 정의 9.2)."""
    raw = copy.deepcopy(MP.raw)
    for s in raw["stations"]:
        s["segment_s"] = 0 if s["id"] == "cock" else 1.0
    assert make_core(mp=config.MapConfig(raw)).line_check_on is False
    for s in raw["stations"]:
        s["segment_s"] = 1.0 if s["loop"] == "dispense" else 0
    assert make_core(mp=config.MapConfig(raw)).line_check_on is True


# --- 시리얼, 시각 ------------------------------------------------------------------

def test_serial_fail_after_three_and_recovers_flag():
    core = make_core()
    at_wait(core)
    for _ in range(2):
        core.serial_result(False)
    assert core.state == "arrived"
    core.serial_result(False)
    out = core.take_outbox()
    assert core.state == "error" and [x["code"] for x in out if x["topic"].endswith("error")] == ["serial_fail"]
    core.serial_result(False)                           # 더 세지 않음
    assert core.serial_fails == 3
    core.serial_result(True)
    assert core.serial_ok and core.state == "error"     # 상태는 관제 명령으로만 바뀜


def test_time_sync_shifts_message_time():
    core = make_core()
    core.handle(CTL.make(m.car_topic(1, m.TIME_SYNC), now=1500.0), 0.0)
    core.take_outbox()
    core.status_msg()
    assert core.take_outbox()[0]["t"] == 1500.0          # 가짜 파이 시각 1000 + 차이 500


# --- 실제 TCP/UDP로 한 바퀴 ---------------------------------------------------------

def test_service_end_to_end():
    line = FakeLine(route((CENTER, 1)))
    link = FakeSerial()
    core = make_core()
    svc = Service(core, line, link, cmd_port=0, hand_port=0, sensor_hz=200, host="127.0.0.1")
    tcp_port, udp_port = svc.ports
    svc.start()
    import threading
    threading.Thread(target=svc.run, daemon=True).start()
    ctl = FakeControl("127.0.0.1", tcp_port)
    try:
        assert ctl.wait_for(m.STATUS)["state"] == "idle"   # 접속하자마자 status
        ctl.start_heartbeat(0.05)
        ctl.send(m.SET_STATION, station="wait_1")
        ctl.wait_for(m.ARRIVED, station="wait_1")
        assert link.moves() == []                          # 켜질 때·위치 지정 때 서보를 안 움직임

        ctl.send_hand(udp_port, [10, 20, 30, 40, 50, 60], 33)
        end = time.monotonic() + 2
        while not link.moves() and time.monotonic() < end:
            time.sleep(0.01)
        assert link.moves()[-1] == b"M 10 20 30 40 50 60 33\n"

        ctl.send_raw(b'{"topic":"car1/goto","seq":99,"t":1.0}\n')     # station 없음
        assert ctl.wait_for(m.REJECT)["cmd"] == "car1/goto"

        line.readings = route((STOPLINE, 3), (CENTER, 5), (STOPLINE, 3))
        ctl.send(m.GOTO, station="storage_1")
        ctl.wait_for(m.ARRIVED, station="storage_1")
        assert line.drives[-1] == STOP

        ctl.stop_heartbeat()
        ctl.wait_for(m.STATUS, state="stopped")            # 1초 넘게 heartbeat 없음 → 멈춤
    finally:
        ctl.close()
        svc.close()
