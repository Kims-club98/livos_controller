# ux/device.py
from contextlib import nullcontext
from control import scheduler as scheduler_module
import streamlit as st
from control.state_manager import (
    set_manual_water_on, 
    set_nft_auto_mode, 
    SERIAL_MAP,
    scheduler
)

def read_durations():
    with scheduler_module.connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS water_durations (
                serial TEXT PRIMARY KEY, seconds INTEGER NOT NULL CHECK(seconds > 0)
            )
        """)
        return dict(db.execute("SELECT serial, seconds FROM water_durations"))


def store_plan(ctrl, plan, *, start):
    if not plan or any(not 1 <= seconds <= 3659 for _, seconds in plan):
        raise ValueError("각 장비의 급수 시간을 1초 이상으로 설정해 주세요.")
    process_lock = getattr(scheduler_module, "control_lock", nullcontext)
    with ctrl.lock, process_lock(), scheduler_module.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if start:
            if db.execute("SELECT 1 FROM queue LIMIT 1").fetchone():
                raise ValueError("기존 순차 급수가 진행 중입니다.")
            names = {serial: name for name, serial in SERIAL_MAP.items()}
            for serial, _ in plan:
                row = db.execute(
                    "SELECT phase, error FROM devices WHERE serial=?", (serial,)
                ).fetchone()
                if row and row[0] in ("수동 급수 명령", "종료 대기"):
                    reason = row[1] or row[0]
                    raise ValueError(f"{names[serial]} · {reason}")
            db.executemany("INSERT INTO queue(serial, duration) VALUES (?, ?)", plan)
        db.executemany("INSERT OR REPLACE INTO water_durations VALUES (?, ?)", plan)


def cancel_water_queue(ctrl):
    # Serialize with the worker; older single-process schedulers use only ctrl.lock.
    process_lock = getattr(scheduler_module, "control_lock", nullcontext)
    with ctrl.lock, process_lock(), scheduler_module.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        head = db.execute("SELECT serial FROM queue ORDER BY rowid LIMIT 1").fetchone()
        if head is None:
            return "이미 종료된 순차 급수입니다."

        serial = head[0]
        state = db.execute(
            "SELECT phase FROM devices WHERE serial = ?", (serial,)
        ).fetchone()
        if state and state[0] in ("수동 급수 명령", "종료 대기"):
            # Leave only the active head until OFF and AUTO have both succeeded.
            db.execute("DELETE FROM queue WHERE serial <> ?", (serial,))
            db.execute(
                "UPDATE devices SET phase = ?, deadline = NULL WHERE serial = ?",
                ("종료 대기", serial),
            )
            return "남은 순서를 취소하고 현재 장비의 급수 중단과 NFT 복귀를 요청했습니다."

        db.execute("DELETE FROM queue")
        return "시작 전인 순차 급수 대기열을 취소했습니다."


def render_timer_card(dev_name: str, end_timestamp: float):
    """타임스탬프 기반 남은 시간 표시 및 JS 동기화"""
    timer_code = f"""
    <div id="timer_{dev_name}" style="font-weight: bold; color: #059669; margin: 5px 0;"></div>
    <script>
    (function() {{
        const key = "timer_end_{dev_name}";
        let endTime = {end_timestamp if end_timestamp else 0} * 1000;

        function updateTimer() {{
            const now = Date.now();
            const remain = Math.max(0, Math.round((endTime - now) / 1000));
            const el = document.getElementById("timer_{dev_name}");
            
            if (remain > 0) {{
                const min = Math.floor(remain / 60);
                const sec = remain % 60;
                if (el) el.innerText = "⏱️ 남은 시간: " + min + "분 " + sec + "초";
            }} else {{
                if (el) el.innerText = "✅ 시간 완료 처리 중...";
            }}
        }}

        updateTimer();
        setInterval(updateTimer, 1000);
    }})();
    </script>
    """
    st.components.v1.html(timer_code, height=45)

def render_device_cards():
    if "devices" not in st.session_state or not st.session_state.devices:
        st.warning("등록된 기기 정보가 없습니다.")
        return

    # --- 상단: 순차 급수 제어 패널 ---
    st.subheader("📋 순차 급수 대기열 제어")
    with st.expander("순차 급수 설정 열기", expanded=True):
        ctrl = scheduler()
        _, queue = ctrl.snapshot()
        selected = st.multiselect("급수할 기기 선택 (선택 순서대로 실행)",
                                  options=list(st.session_state.devices))
        plan = []
        if selected:
            saved = read_durations()
            for index, name in enumerate(selected, start=1):
                serial = SERIAL_MAP[name]
                default = {"정식기 8호": 180, "정식기 9호": 60}.get(name, 30)
                minutes, seconds = divmod(saved.get(serial, default), 60)
                minute_key = f"queue_minutes_{serial}"
                second_key = f"queue_seconds_{serial}"
                st.session_state.setdefault(minute_key, minutes)
                st.session_state.setdefault(second_key, seconds)
                st.write(f"{index}. {name}")
                left, right = st.columns(2)
                minutes = left.number_input("분", 0, 60, step=1, key=minute_key)
                seconds = right.number_input("초", 0, 59, step=1, key=second_key)
                plan.append((serial, minutes * 60 + seconds))

        save_only = st.button("장비별 시간 저장", disabled=not plan)
        start = st.button("🚀 순차 급수 시작", type="primary",
                          disabled=not plan or bool(queue), use_container_width=True)
        if save_only or start:
            try:
                store_plan(ctrl, plan, start=start)
            except ValueError as exc:
                st.warning(str(exc))
            else:
                if start:
                    st.rerun()
                st.toast("선택한 장비의 기본 급수 시간을 저장했습니다.")
        if st.button("⏹ 순차 급수 중단", key="cancel_water_queue",
                     disabled=not queue, use_container_width=True):
            st.toast(cancel_water_queue(ctrl))
            st.rerun()

    st.divider()

    # --- 하단: 개별 장비 카드 그리드 ---
    cols = st.columns(4)
    for idx, (dev_name, dev_data) in enumerate(st.session_state.devices.items()):
        with cols[idx % 4]:
            with st.container(border=True):
                st.subheader(dev_name)
                
                mode = dev_data.get("mode", "NFT")
                is_active = dev_data.get("water_active", False)
                end_timestamp = dev_data.get("end_timestamp")
                
                if mode == "MANUAL" and is_active:
                    st.markdown("🟢 **수동 급수 중 (ON)**")
                    
                    if end_timestamp:
                        render_timer_card(dev_name, end_timestamp)
                    
                    if st.button("⏹ 즉시 중단 (NFT 복귀)", key=f"btn_stop_{dev_name}", type="primary", use_container_width=True):
                        set_nft_auto_mode(dev_name, dev_data)
                else:
                    st.markdown("🔵 **NFT 자동 모드 (AUTO)**")
                    if st.button("💧 개별 수동 급수 (5분)", key=f"btn_on_{dev_name}", type="secondary", use_container_width=True):
                        set_manual_water_on(dev_name, dev_data, duration_seconds=300)