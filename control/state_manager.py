# control/state_manager.py
import math
import time
import streamlit as st
from control.api_client import get_device_status

SERIAL_MAP = {
    "정식기 1호": "gr04dec103h1dd",
    "정식기 2호": "gr04dec103h101",
    "정식기 3호": "gr04dec103h103",
    "정식기 4호": "gr04dec103h104",
    "정식기 5호": "gr04dec103h105",
    "정식기 6호": "gr04dec103h106",
    "정식기 7호": "gr04dec103h107",
    "정식기 8호": "gr04dec103h108",
    "정식기 9호": "gr04dec103h109",
    "정식기 10호": "gr04dec103h110",
    "정식기 11호": "gr04dec103h111",
    "정식기 12호": "gr04dec103h112",
    "정식기 13호": "gr04dec103h113",
    "정식기 14호": "gr04dec103h114",
    "정식기 15호": "gr04dec103h115",
    "정식기 16호": "gr04dec103h116",
    "정식기 17호": "gr04dec103h117",
    "정식기 18호": "gr04dec103h118",
    "이식기 1호": "gr04dec103h119",
    "이식기 2호": "gr04dec103h120",
}

def init_device_states():
    """20개 장비 초기 상태 및 타이머 세션 초기화"""
    devices = {}
    for name, serial in SERIAL_MAP.items():
        dev_type = "정식기" if "정식기" in name else "이식기"
        devices[name] = {
            "type": dev_type,
            "serial": serial,
            "mode": "NFT",
            "water_active": False,
            "end_timestamp": None
        }
    return devices

def format_time(seconds: int) -> str:
    """초 단위 시간을 문자열로 변환"""
    minutes = max(0, seconds) // 60
    rem_seconds = max(0, seconds) % 60
    if minutes > 0:
        return f"{minutes}분 {rem_seconds}초"
    return f"{rem_seconds}초"

from control.scheduler import Scheduler, connection
from control.api_client import get_raw_token


@st.cache_resource
def _create_scheduler(_token):
    return Scheduler(_token)


def scheduler():
    token = get_raw_token()
    if not token:
        st.error("LIVOS_TOKEN 또는 LIVOS_USER_TOKEN 설정을 확인하세요.")
        st.stop()
    ctrl = _create_scheduler(token)
    with ctrl.lock:
        ctrl.token = token
    return ctrl


def restore_timers():
    states, queue = scheduler().snapshot()
    for name, dev in st.session_state.devices.items():
        record = states.get(dev["serial"])
        if record:
            phase, deadline, error = record
            dev.update(mode="NFT" if phase == "NFT 복귀 명령" else "MANUAL",
                       water_active=phase != "NFT 복귀 명령",
                       end_timestamp=deadline if phase == "수동 급수 명령" else None)
            if phase == "종료 대기":
                st.warning(f"{name} 종료 확인 대기")
                if error:
                    st.caption(f"최근 명령 오류: {error}")
    if queue:
        names = {serial: name for name, serial in SERIAL_MAP.items()}
        serial, duration = queue[0]
        name = names.get(serial, serial)
        phase, deadline, _ = states.get(serial, (None, None, None))
        if phase == "수동 급수 명령" and deadline is not None:
            remaining = max(0, math.ceil(deadline - time.time()))
            st.info(f"{name} 급수 실행 중 · 남은 시간 {format_time(remaining)}")
            if duration > 0:
                st.progress(1 - min(remaining, duration) / duration)
        elif phase == "종료 대기":
            st.info(f"{name} · 종료 확인 중")
        else:
            st.info(f"{name} · 급수 시작 대기 중")
        if len(queue) > 1:
            st.caption("다음 급수 순서 · " + " → ".join(names.get(s, s) for s, _ in queue[1:]))


def set_manual_water_on(device_name, device_data, duration_seconds=0):
    ctrl = scheduler()
    serial = device_data["serial"]
    with ctrl.lock:
        if serial in dict(ctrl.snapshot()[1]):
            st.warning("순차 급수에 등록된 장비입니다.")
            return
        ctrl.start(serial, duration_seconds)
    st.rerun()


def set_nft_auto_mode(device_name, device_data):
    scheduler().stop(device_data["serial"])
    st.rerun()


def process_water_queue(selected_devices, duration_seconds):
    ctrl = scheduler()
    serials = [SERIAL_MAP[name] for name in selected_devices]
    with ctrl.lock:
        states, _ = ctrl.snapshot()
        blocked = []
        for name in selected_devices:
            phase, _, error = states.get(SERIAL_MAP[name], (None, None, None))
            if phase in ("수동 급수 명령", "종료 대기"):
                message = f"{name} · {phase}"
                if error:
                    message += f" · {error}"
                blocked.append(message)
        if blocked:
            for message in blocked:
                st.warning(message)
            return
        if not ctrl.enqueue(serials, duration_seconds):
            st.warning("기존 순차 급수가 진행 중입니다.")
            return
    st.rerun()


def control_all(start):
    ctrl = scheduler()
    with ctrl.lock:
        with connection() as db:
            db.execute("DELETE FROM queue")
        for serial in SERIAL_MAP.values():
            if start:
                ctrl.start(serial, 0)
            else:
                ctrl.stop(serial)


def sync_with_livos_server():
    """수동 급수 중인 상태를 지키며 LIVOS 상태 동기화"""
    if "devices" not in st.session_state:
        return

    for dev_name, dev_data in st.session_state.devices.items():
        if dev_data.get("water_active") and dev_data.get("end_timestamp"):
            continue
            
        try:
            server_info = get_device_status(dev_data["serial"])
            if server_info:
                # 백엔드의 waterLevel 응답값 체크
                w_level = str(server_info.get("waterLevel", "")).upper()
                is_watering = w_level == "ON" or server_info.get("waterActive", False)
                dev_data["water_active"] = is_watering
                if is_watering:
                    dev_data["mode"] = "MANUAL"
        except Exception as e:
            print(f"[{dev_name}] 동기화 실패: {e}")
