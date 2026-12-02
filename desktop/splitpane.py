"""分栏分割条（split pane）的核心布局逻辑。

模块刻意做成纯函数集合：不依赖任何 UI 框架，输入输出都是普通字典，
因此既可以在渲染层复用，也能脱离界面直接测试。

题目中的六个关键行为分别由六个入口实现：

* :func:`spl_ratio_space`  —— 宽度按容器比例换算，不再用鼠标绝对坐标。
* :func:`spl_min_clamp`    —— 拖到极限时按两侧最小宽度夹取。
* :func:`spl_reset_ratio`  —— 双击复位回到比例基准，而不是固定像素。
* :func:`spl_save_throttle`—— 拖动过程中按时间间隔节流保存，松手时强制落盘。
* :func:`spl_frame_merge`  —— 同一帧内的多次拖动更新合并为一次重排。
* :func:`spl_restore_check`—— 恢复布局时按当前窗口尺寸校验并夹取。

其余入口是在这六个行为之上搭起来的数据管线：加载、构建、渲染、校验、
指标、审计、兜底、确定性检查与拖动回放。
"""

import hashlib
import json
import math

DEFAULT_RATIO = 0.5
DEFAULT_MIN_LEFT = 0.0
DEFAULT_MIN_RIGHT = 0.0
DEFAULT_SPLITTER = 0.0
DEFAULT_SAVE_INTERVAL = 250.0  # 毫秒

EPS = 1e-9
_UNKNOWN = float("nan")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _finite(value, default=0.0):
    """尽量把输入转成有限浮点数；失败或 NaN/Inf 时退回 ``default``。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _clamp(value, lower, upper):
    if upper < lower:
        return float(lower)
    if value < lower:
        return float(lower)
    if value > upper:
        return float(upper)
    return float(value)


def _flag(value, default=False):
    if value is None:
        return default
    return bool(value)


def _coerce_state(value):
    """把多种输入形态归一成状态字典。

    支持：字典（浅拷贝）、JSON 字符串、数字（视为容器宽度）、更新列表。
    无法识别的输入返回空字典，由调用方补默认值。
    """
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return {}
        return _coerce_state(parsed)
    if isinstance(value, (list, tuple)):
        return {"updates": list(value)}
    if isinstance(value, bool) or value is None:
        return {}
    if isinstance(value, (int, float)):
        return {"container": float(value)}
    return {}


def _resolve_ratio(state, usable, baseline):
    """求分割比例。

    优先级：显式 ratio > 相对容器的指针位置 > 左栏像素 > 基准比例。
    指针坐标必须先减去容器左边界再除以可用宽度，这样窗口缩放、换显示器后
    比例仍然正确。
    """
    explicit = state.get("ratio")
    if explicit is not None:
        return _clamp(_finite(explicit, baseline), 0.0, 1.0)

    pointer = state.get("pointer_x", state.get("mouse_x"))
    if pointer is not None and usable > EPS:
        origin = _finite(state.get("container_left", state.get("origin", 0.0)), 0.0)
        return _clamp((_finite(pointer, origin) - origin) / usable, 0.0, 1.0)

    left = state.get("left")
    if left is not None and usable > EPS:
        return _clamp(_finite(left, baseline * usable) / usable, 0.0, 1.0)

    return baseline


def _layout(value):
    """归一化后的完整布局状态。"""
    state = _coerce_state(value)
    container = max(_finite(state.get("container"), 0.0), 0.0)
    splitter = max(_finite(state.get("splitter"), DEFAULT_SPLITTER), 0.0)
    min_left = max(_finite(state.get("min_left"), DEFAULT_MIN_LEFT), 0.0)
    min_right = max(_finite(state.get("min_right"), DEFAULT_MIN_RIGHT), 0.0)
    baseline = _clamp(
        _finite(
            state.get("baseline_ratio", state.get("initial_ratio", DEFAULT_RATIO)),
            DEFAULT_RATIO,
        ),
        0.0,
        1.0,
    )
    usable = max(container - splitter, 0.0)
    ratio = _resolve_ratio(state, usable, baseline)

    return {
        "container": container,
        "splitter": splitter,
        "usable": usable,
        "min_left": min_left,
        "min_right": min_right,
        "baseline_ratio": baseline,
        "ratio": ratio,
        "saved_container": _finite(state.get("saved_container"), container),
        "tolerance": max(_finite(state.get("tolerance"), 1.0), 0.0),
        "dragging": _flag(state.get("dragging"), False),
        "dirty": _flag(state.get("dirty"), False),
        "last_save": _finite(state.get("last_save"), 0.0),
        "now": _finite(state.get("now"), 0.0),
        "save_interval": max(
            _finite(
                state.get("save_interval", state.get("interval")),
                DEFAULT_SAVE_INTERVAL,
            ),
            0.0,
        ),
        "frame": int(_finite(state.get("frame"), 0.0)),
        "updates": state.get("updates", state.get("pending_updates")),
        "commit": _flag(state.get("commit", state.get("flush")), False),
    }


def _geometry_from(layout, ratio):
    usable = layout["usable"]
    ratio = _clamp(ratio, 0.0, 1.0)
    left = usable * ratio
    return {
        "container": layout["container"],
        "usable": usable,
        "splitter": layout["splitter"],
        "ratio": ratio,
        "right_ratio": 1.0 - ratio,
        "left": left,
        "right": usable - left,
        "splitter_x": left,
    }


def _update_ratio(item, fallback, usable):
    """把单次拖动更新（字典/数值）换算成比例。"""
    if isinstance(item, dict):
        if item.get("ratio") is not None:
            return _clamp(_finite(item.get("ratio"), fallback), 0.0, 1.0)
        if item.get("pointer_x", item.get("mouse_x")) is not None:
            pointer = _finite(item.get("pointer_x", item.get("mouse_x")), 0.0)
            origin = _finite(item.get("container_left", item.get("origin", 0.0)), 0.0)
            if usable > EPS:
                return _clamp((pointer - origin) / usable, 0.0, 1.0)
        if item.get("left") is not None and usable > EPS:
            return _clamp(_finite(item.get("left"), fallback * usable) / usable, 0.0, 1.0)
        return fallback
    if isinstance(item, bool) or item is None:
        return fallback
    return _clamp(_finite(item, fallback), 0.0, 1.0)


def _clamped_ratio(layout, ratio):
    """按当前布局的最小宽度约束夹取比例。"""
    return spl_min_clamp(dict(layout, ratio=ratio))


# ---------------------------------------------------------------------------
# 六个核心行为
# ---------------------------------------------------------------------------

def spl_ratio_space(state=None):
    """按容器比例计算两侧宽度。

    传入 ``pointer_x`` 时按“相对容器”换算比例，因此窗口缩放或跨显示器后
    不会因为绝对坐标变化而错位。
    """
    layout = _layout(state)
    return _geometry_from(layout, layout["ratio"])


def spl_min_clamp(state=None):
    """把比例夹取到两侧最小宽度允许的区间。

    - 可用宽度足够：夹取到 ``[min_left/usable, 1 - min_right/usable]``。
    - 可用宽度不足：按两侧最小宽度的比例分配（两栏都会被压扁），并标记
      ``squeezed``，让调用方知道此时无法同时满足两个最小约束。
    """
    layout = _layout(state)
    usable = layout["usable"]
    min_left = layout["min_left"]
    min_right = layout["min_right"]
    ratio = layout["ratio"]
    squeezed = False
    clamped = False
    reason = "ok"

    if usable <= EPS:
        squeezed = True
        reason = "no_usable_space"
        if min_left + min_right > EPS:
            ratio = min_left / (min_left + min_right)
        else:
            ratio = layout["baseline_ratio"]
        lower = upper = ratio
    elif min_left + min_right > usable + EPS:
        squeezed = True
        reason = "min_widths_exceed_container"
        total = min_left + min_right
        ratio = min_left / total if total > EPS else layout["baseline_ratio"]
        lower = upper = ratio
    else:
        lower = min_left / usable
        upper = 1.0 - min_right / usable
        new_ratio = _clamp(ratio, lower, upper)
        clamped = abs(new_ratio - ratio) > EPS
        if clamped:
            reason = "clamped_to_min_width"
        ratio = new_ratio

    geometry = _geometry_from(layout, ratio)
    return {
        "container": layout["container"],
        "usable": usable,
        "ratio": geometry["ratio"],
        "left": geometry["left"],
        "right": geometry["right"],
        "min_left": min_left,
        "min_right": min_right,
        "lower_ratio": _clamp(lower, 0.0, 1.0),
        "upper_ratio": _clamp(upper, 0.0, 1.0),
        "clamped": clamped,
        "squeezed": squeezed,
        "min_satisfied": not squeezed,
        "reason": reason,
    }


def spl_reset_ratio(state=None):
    """双击复位：回到比例基准，而不是某组初始像素值。

    比例基准与窗口尺寸无关，因此在任意窗口大小下复位后的视觉比例都一致。
    """
    layout = _layout(state)
    state = _coerce_state(state)
    baseline = layout["baseline_ratio"]
    if state.get("reset_ratio") is not None:
        baseline = _clamp(_finite(state.get("reset_ratio"), baseline), 0.0, 1.0)
    geometry = _geometry_from(layout, baseline)
    return {
        "container": layout["container"],
        "usable": layout["usable"],
        "ratio": geometry["ratio"],
        "baseline_ratio": baseline,
        "left": geometry["left"],
        "right": geometry["right"],
        "reset": True,
        "basis": "ratio",
    }


def spl_save_throttle(state=None):
    """拖动过程中的保存节流。

    拖动中只在距上次保存超过 ``save_interval`` 时落盘；松手（``dragging``
    为假）时若有未保存的变更则强制落盘。这样即使拖到一半关闭窗口，
    最近一次变更也已经被持久化。
    """
    layout = _layout(state)
    state = _coerce_state(state)
    now = layout["now"]
    last_save = layout["last_save"]
    interval = max(
        _finite(
            state.get("save_interval", state.get("interval")),
            DEFAULT_SAVE_INTERVAL,
        ),
        0.0,
    )
    dragging = layout["dragging"]
    ratio = layout["ratio"]

    dirty = layout["dirty"]
    if state.get("ratio") is not None:
        dirty = True
    if state.get("pending_ratio") is not None:
        ratio = _clamp(_finite(state.get("pending_ratio"), ratio), 0.0, 1.0)
        dirty = True

    if dragging:
        should_save = dirty and (now - last_save) >= interval
        reason = "interval" if should_save else ("throttled" if dirty else "idle")
    else:
        should_save = dirty
        reason = "release" if should_save else "idle"

    if should_save:
        last_save = now
        dirty = False

    return {
        "should_save": should_save,
        "last_save": last_save,
        "ratio": ratio,
        "dirty": dirty,
        "dragging": dragging,
        "interval": interval,
        "reason": reason,
        "throttled": bool(dragging and not should_save and dirty),
    }


def spl_frame_merge(state=None):
    """把同一帧内累积的多次拖动更新合并成一次重排。

    只保留最后一次更新的比例，其余丢弃；返回 ``dropped`` 以便观测合并效果。
    这样长列表拖动时每帧最多触发一次布局，避免宽度抖动与掉帧。
    """
    layout = _layout(state)
    state = _coerce_state(state)
    updates = state.get("updates", state.get("pending_updates"))
    if updates is None and state.get("pending_ratio") is not None:
        updates = [state.get("pending_ratio")]
    if isinstance(updates, dict):
        updates = [updates]
    if not isinstance(updates, (list, tuple)):
        updates = []

    current = layout["ratio"]
    merged = []
    for item in updates:
        current = _update_ratio(item, current, layout["usable"])
        merged.append(current)

    ratio = merged[-1] if merged else layout["ratio"]
    committed = bool(merged) or layout["commit"]

    return {
        "ratio": ratio,
        "committed": committed,
        "merged": len(merged),
        "dropped": max(len(merged) - 1, 0),
        "frame": layout["frame"],
        "updates": merged,
        "pending": None,
        "coalesced": len(merged) > 1,
    }


def spl_restore_check(state=None):
    """恢复布局时按当前窗口校验。

    保存的比例是相对的，换窗口后仍可用；但若保存值非法、容器不可用，
    或者当前窗口放不下两侧最小宽度，则回退到基准比例并标记状态。
    """
    layout = _layout(state)
    state = _coerce_state(state)
    container = layout["container"]
    raw_saved = state.get("saved_ratio")
    if raw_saved is None:
        raw_saved = state.get("ratio")
    if raw_saved is None:
        saved_ratio = layout["baseline_ratio"]
        ratio_valid = True
    else:
        candidate = _finite(raw_saved, _UNKNOWN)
        ratio_valid = math.isfinite(candidate) and 0.0 <= candidate <= 1.0
        saved_ratio = _clamp(
            candidate if math.isfinite(candidate) else layout["baseline_ratio"],
            0.0,
            1.0,
        )

    clamped = spl_min_clamp(dict(layout, ratio=saved_ratio))
    ratio = clamped["ratio"]
    degraded = clamped["squeezed"]
    rescaled = abs(layout["saved_container"] - container) > layout["tolerance"]

    errors = []
    if container <= EPS:
        errors.append("container_unusable")
    if not ratio_valid:
        errors.append("saved_ratio_out_of_range")
    valid = not errors
    fallback = not valid or degraded
    if not valid:
        ratio = layout["baseline_ratio"]
        geometry = _geometry_from(layout, ratio)
    else:
        geometry = _geometry_from(layout, ratio)

    if errors:
        reason = errors[0]
    elif degraded:
        reason = clamped["reason"]
    elif rescaled:
        reason = "rescaled_to_current_container"
    else:
        reason = "ok"

    return {
        "valid": valid,
        "fallback": fallback,
        "ratio": geometry["ratio"],
        "saved_ratio": saved_ratio,
        "saved_container": layout["saved_container"],
        "container": container,
        "usable": layout["usable"],
        "left": geometry["left"],
        "right": geometry["right"],
        "rescaled": rescaled,
        "degraded": degraded,
        "squeezed": degraded,
        "reason": reason,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 数据管线
# ---------------------------------------------------------------------------

def load_splitpane(value=None):
    """加载布局配置（支持字典或 JSON 字符串），并补齐默认值。"""
    state = _coerce_state(value)
    layout = _layout(state)
    errors = []
    if isinstance(value, str) and value.strip() and not state:
        errors.append("unparsable_json")
    if layout["container"] <= 0 and "container" in state:
        errors.append("invalid_container")
    layout["loaded"] = not errors
    layout["errors"] = errors
    return layout


def build_splitpane(value=None):
    """从部分配置构建可直接用于渲染的布局。"""
    layout = _layout(value)
    clamped = spl_min_clamp(layout)
    built = dict(layout)
    built["ratio"] = clamped["ratio"]
    built["clamped"] = clamped["clamped"]
    built["squeezed"] = clamped["squeezed"]
    built["geometry"] = _geometry_from(built, clamped["ratio"])
    return built


def render_splitpane(value=None):
    """输出像素级几何：左右宽度与分割条位置。"""
    built = build_splitpane(value)
    geometry = _geometry_from(built, built["ratio"])
    geometry["frame"] = built["frame"]
    return geometry


def validate_splitpane(value=None):
    """校验布局参数，返回错误与警告列表。"""
    layout = _layout(value)
    state = _coerce_state(value)
    errors = []
    warnings = []

    if layout["container"] <= EPS:
        errors.append("container_must_be_positive")
    if layout["splitter"] > layout["container"] + EPS:
        warnings.append("splitter_larger_than_container")
    if layout["min_left"] + layout["min_right"] > layout["usable"] + EPS:
        errors.append("min_widths_exceed_usable_space")

    raw_ratio = state.get("ratio")
    if raw_ratio is not None:
        candidate = _finite(raw_ratio, _UNKNOWN)
        if not (math.isfinite(candidate) and 0.0 <= candidate <= 1.0):
            errors.append("ratio_out_of_bounds")
    if state.get("save_interval", state.get("interval")) is not None:
        candidate = _finite(
            state.get("save_interval", state.get("interval")),
            DEFAULT_SAVE_INTERVAL,
        )
        if candidate < 0:
            errors.append("save_interval_must_be_non_negative")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "ratio": layout["ratio"],
        "container": layout["container"],
        "usable": layout["usable"],
    }


def metrics_splitpane(value=None):
    """统计布局指标，便于日志与监控。"""
    built = build_splitpane(value)
    geometry = _geometry_from(built, built["ratio"])
    usable = built["usable"]
    container = built["container"]
    ratio = geometry["ratio"]

    return {
        "container": container,
        "usable": usable,
        "splitter": built["splitter"],
        "ratio": ratio,
        "left": geometry["left"],
        "right": geometry["right"],
        "left_share": ratio,
        "right_share": 1.0 - ratio,
        "splitter_share": (built["splitter"] / container) if container > EPS else 0.0,
        "min_left_share": (built["min_left"] / usable) if usable > EPS else 0.0,
        "min_right_share": (built["min_right"] / usable) if usable > EPS else 0.0,
        "clamped": built["clamped"],
        "squeezed": built["squeezed"],
        "baseline_ratio": built["baseline_ratio"],
    }


def audit_splitpane(value=None):
    """对一次布局做结构审计，聚合若干布尔检查。"""
    layout = _layout(value)
    state = _coerce_state(value)

    raw_ratio = state.get("ratio")
    if raw_ratio is None:
        ratio_in_bounds = True
    else:
        candidate = _finite(raw_ratio, _UNKNOWN)
        ratio_in_bounds = math.isfinite(candidate) and 0.0 <= candidate <= 1.0

    interval = _finite(
        state.get("save_interval", state.get("interval")),
        DEFAULT_SAVE_INTERVAL,
    )

    checks = {
        "container_positive": layout["container"] > EPS,
        "ratio_in_bounds": ratio_in_bounds,
        "min_widths_fit": layout["min_left"] + layout["min_right"]
        <= layout["usable"] + EPS,
        "save_interval_non_negative": interval >= 0,
        "splitter_within_container": layout["splitter"] <= layout["container"] + EPS,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "ratio": layout["ratio"],
        "container": layout["container"],
    }


def fallback_splitpane(value=None):
    """当布局不可用时给出一份确定性的安全布局。"""
    layout = _layout(value)
    validation = validate_splitpane(value)
    restore = spl_restore_check(value)

    usable = layout["usable"]
    ratio = layout["baseline_ratio"]
    if validation["valid"] and not restore["degraded"]:
        ratio = _clamp(restore["ratio"], 0.0, 1.0)
        applied = False
        reason = "ok"
    else:
        applied = True
        if validation["errors"]:
            reason = validation["errors"][0]
        else:
            reason = restore["reason"]

    min_left = min(layout["min_left"], usable)
    min_right = min(layout["min_right"], max(usable - min_left, 0.0))

    safe = dict(layout)
    safe["ratio"] = ratio
    safe["min_left"] = min_left
    safe["min_right"] = min_right
    safe["fallback"] = applied
    safe["reason"] = reason
    safe["geometry"] = _geometry_from(safe, ratio)
    return safe


def determinism_splitpane(value=None):
    """同一输入重复构建应得到完全一致的结果。"""
    first = build_splitpane(value)
    second = build_splitpane(value)

    payload_one = json.dumps(first, sort_keys=True, separators=(",", ":"))
    payload_two = json.dumps(second, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload_one.encode("utf-8")).hexdigest()[:16]

    return {
        "deterministic": payload_one == payload_two,
        "digest": digest,
        "ratio": first["ratio"],
    }


def replay_splitpane(value=None):
    """按顺序回放一组拖动更新，返回每帧夹取后的比例。"""
    state = _coerce_state(value)
    layout = _layout(state)
    updates = state.get("updates", state.get("pending_updates"))
    if updates is None and state.get("pending_ratio") is not None:
        updates = [state.get("pending_ratio")]
    if isinstance(updates, dict):
        updates = [updates]
    if not isinstance(updates, (list, tuple)):
        updates = []

    current = layout["ratio"]
    history = []
    last_squeezed = layout["min_left"] + layout["min_right"] > layout["usable"] + EPS

    for item in updates:
        current = _update_ratio(item, current, layout["usable"])
        clamped = _clamped_ratio(layout, current)
        current = clamped["ratio"]
        last_squeezed = clamped["squeezed"]
        history.append(current)

    geometry = _geometry_from(layout, current)
    return {
        "frames": len(updates),
        "history": history,
        "final_ratio": geometry["ratio"],
        "final_left": geometry["left"],
        "final_right": geometry["right"],
        "squeezed": last_squeezed,
    }
