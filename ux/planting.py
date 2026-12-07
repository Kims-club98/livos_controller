"""Streamlit 재배 일자 일괄 입력 화면."""
from datetime import date, datetime
import sqlite3
import requests
from control.api_client import BASE_URL, get_raw_token
from contextlib import closing
from pathlib import Path

import streamlit as st


DATABASE = Path(__file__).resolve().parents[1] / "planting.sqlite3"


def save_dates(rows):
    with closing(sqlite3.connect(DATABASE, timeout=10)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS planting_dates (
                machine INTEGER NOT NULL, level INTEGER NOT NULL, side TEXT NOT NULL,
                sowing TEXT NOT NULL, transplant TEXT NOT NULL, planting TEXT NOT NULL,
                PRIMARY KEY (machine, level, side, planting)
            )
        """)
        db.executemany("""
            INSERT INTO planting_dates VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(machine, level, side, planting) DO UPDATE SET
                sowing=excluded.sowing, transplant=excluded.transplant
        """, rows)


def read_dates():
    if not DATABASE.exists():
        return []
    with closing(sqlite3.connect(DATABASE)) as db:
        return db.execute("""
            SELECT machine, level, side, sowing, transplant, planting
            FROM planting_dates ORDER BY planting DESC, machine, level, side
        """).fetchall()


def display_rows(rows):
    return [
        {"재배 단": f"{machine}{side}-{level}", "파종일": sowing,
         "이식일": transplant, "정식일": planting}
        for machine, level, side, sowing, transplant, planting in rows
    ]


def render_planting_panel():
    sides = st.multiselect("적용 방향", ["I", "O"], default=["I", "O"], key="crop_sides")
    cols = st.columns(3)
    sowing, transplant, planting = [
        col.date_input(label, value=None, format="YYYY-MM-DD", key=key)
        for col, label, key in zip(cols, ("파종일", "이식일", "정식일"),
                                   ("crop_sowing", "crop_transplant", "crop_planting"))
    ]
    machines = st.multiselect("정식기 선택", list(range(1, 19)),
                              format_func=lambda n: f"정식기 {n}호", key="crop_machines")
    targets = []
    for machine in sorted(machines):
        first, last = st.select_slider(
            f"정식기 {machine}호 · 단 범위", options=list(range(1, 6)),
            value=(1, 1), format_func=lambda n: f"{n}단", key=f"crop_levels_{machine}",
        )
        targets.extend((machine, level, side) for level in range(first, last + 1)
                       for side in sides)

    valid = all((sowing, transplant, planting))
    if valid and not sowing <= transplant <= planting:
        st.warning("파종일 ≤ 이식일 ≤ 정식일 순서로 입력해 주세요.")
        valid = False
    rows = []
    if targets and valid:
        rows = [(*target, sowing.isoformat(), transplant.isoformat(), planting.isoformat())
                for target in targets]
        st.dataframe(display_rows(rows), hide_index=True, use_container_width=True)

    if st.button(f"현재 PC에 저장 ({len(targets)}개 기록)",
                 type="primary", disabled=not rows, key="save_crop_dates"):
        try:
            save_dates(rows)
            st.success(f"현재 PC에 {len(rows)}개 기록을 저장했습니다.")
        except sqlite3.Error as exc:
            st.error(f"저장 실패: {exc}")

    render_remote(targets, rows)

    if st.checkbox("현재 PC에 저장한 재배 기록 보기", key="show_crop_dates"):
        try:
            saved = read_dates()
            if saved:
                st.dataframe(display_rows(saved), hide_index=True, use_container_width=True)
            else:
                st.info("아직 저장된 기록이 없습니다.")
        except sqlite3.Error as exc:
            st.error(f"기록 조회 실패: {exc}")


FIELDS = ("seeding", "first_transplant", "second_transplant")
LABELS = ("파종", "이식", "정식")


def resolve_layers(session, module_ids, facility, targets):
    resolved = {}
    for module_name, module_id in module_ids.items():
        response = session.get(
            f"{BASE_URL}/core/v1/cultivation/module/layers/{module_id}/", timeout=10
        )
        response.raise_for_status()
        body = response.json()
        if body.get("success") is not True:
            raise ValueError(f"{module_name} 조회 실패")
        module = body["data"]["module"]
        if (module["name"], module["facility_name"], str(module["id"])) != (
            module_name, facility, str(module_id)
        ):
            raise ValueError(f"{module_name} 모듈 ID 또는 농장명이 일치하지 않습니다.")
        for layer in module["layers"]:
            name = layer["layer_name"]
            if name not in targets or name.split("-")[0] != module_name:
                continue
            ids = (layer["cultivation_id"], layer["layer_id"], layer["product_id"])
            if name in resolved or any(type(x) is not int or x <= 0 for x in ids):
                raise ValueError(f"{name}의 재배 기록 ID를 확인해 주세요.")
            current = {}
            for field, label in zip(FIELDS, LABELS):
                if field not in layer:
                    raise ValueError(f"{name}: 조회 응답에 {field}({label}일)가 없습니다. layers 한 행의 필드 이름을 확인해 주세요.")
                value = layer[field]
                if value in ("", None):
                    current[field] = None
                elif isinstance(value, str):
                    try:
                        current[field] = date.fromisoformat(value).isoformat()
                    except ValueError:
                        current[field] = datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
                else:
                    raise ValueError(f"{name}: {label}일 형식을 확인해 주세요.")
            resolved[name] = (dict(zip(("id", "layer_id", "product_id"), ids)), current)
    missing = set(targets) - set(resolved)
    if missing:
        raise ValueError("조회되지 않은 단: " + ", ".join(sorted(missing)))
    return resolved


def load_snapshot(session, rows):
    modules = {}
    names = []
    for machine, level, side, *_ in rows:
        module = f"{machine}{side}"
        modules[module] = 285 + 2 * (machine - 1) + int(side == "O")
        names.append(f"{module}-{level}")
    return resolve_layers(session, modules, "구로농장", names)


def compare(rows, snapshot):
    table = []
    updates = []
    for machine, level, side, *dates in rows:
        name = f"{machine}{side}-{level}"
        ids, current = snapshot[name]
        for field, label, new in zip(FIELDS, LABELS, dates):
            old = current[field]
            changed = old != new
            table.append({"재배 단": name, "항목": label + "일", "기존 날짜": old or "미입력",
                          "입력 날짜": new, "처리": "변경" if changed else "동일"})
            if changed:
                updates.append((name, label, {**ids, field: new}))
    return table, updates


ERRORS = (requests.RequestException, KeyError, ValueError, TypeError, AttributeError)


def authenticated_session():
    token = get_raw_token()
    if not token:
        raise ValueError("LIVOS_TOKEN 설정을 확인해 주세요.")
    session = requests.Session()
    session.headers.update({"Authorization": f"Token {token}"})
    return session


@st.dialog("LIVOS 재배 일자를 변경하시겠습니까?")
def confirm_dates(rows, snapshot):
    table, updates = compare(rows, snapshot)
    st.write(f"선택한 {len(rows)}개 재배 단에서 날짜 {len(updates)}건을 변경합니다.")
    st.dataframe(table, hide_index=True, use_container_width=True)
    yes, no = st.columns(2)
    if no.button("취소", key="cancel_crop_put"):
        st.rerun()
    if not yes.button("확인하고 반영", type="primary", disabled=not updates):
        return

    completed = 0
    stage = "기존 기록 재확인"
    try:
        with authenticated_session() as session:
            if load_snapshot(session, rows) != snapshot:
                raise ValueError("조회 후 기록이 달라졌습니다. 변경 내용을 다시 확인해 주세요.")
            for name, label, payload in updates:
                stage = f"{name} {label}일"
                response = session.put(
                    f"{BASE_URL}/core/v1/cultivation/update/", json=payload, timeout=10
                )
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError(f"HTTP {response.status_code}")
                if response.content.strip():
                    body = response.json()
                    if isinstance(body, dict) and body.get("success") is False:
                        raise ValueError("LIVOS 저장 실패 응답")
                completed += 1
        result = ("success", f"LIVOS에서 날짜 {completed}건의 저장 요청에 성공 응답을 받았습니다.")
    except ERRORS as exc:
        result = ("error", f"{stage}에서 중단했습니다. 성공 응답 {completed}건. {exc} 다시 조회해 주세요.")
    st.session_state.pop("crop_remote_view", None)
    st.session_state.crop_save_result = result
    st.rerun()


def render_remote(targets, rows):
    st.markdown("**LIVOS 기존 재배 기록**")
    notice = st.session_state.pop("crop_save_result", None)
    if notice:
        getattr(st, notice[0])(notice[1])
    if not targets:
        st.session_state.pop("crop_remote_view", None)
        st.caption("정식기와 적용 방향을 선택하면 기존 날짜를 조회합니다.")
        return

    selection = tuple(targets)
    cached = st.session_state.get("crop_remote_view")
    reload_clicked = st.button("LIVOS 기존 기록 다시 조회")
    if not cached or cached[0] != selection or reload_clicked:
        try:
            with authenticated_session() as session:
                snapshot = load_snapshot(session, targets)
            cached = (selection, snapshot, "")
        except ERRORS as exc:
            cached = (selection, None, str(exc))
        st.session_state["crop_remote_view"] = cached

    _, snapshot, error = cached
    if snapshot is None:
        st.error(f"LIVOS 기존 기록 조회 실패: {error}")
        return

    records = []
    for machine, level, side in targets:
        name = f"{machine}{side}-{level}"
        current = snapshot[name][1]
        record = {"재배 단": name}
        for field, label in zip(FIELDS, LABELS):
            record[label + "일"] = current[field] or "미입력"
        records.append(record)
    st.dataframe(records, hide_index=True, use_container_width=True)
    if st.button("변경 내용 확인", disabled=not rows):
        confirm_dates(rows, snapshot)
