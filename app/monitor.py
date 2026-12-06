# -*- coding: utf-8 -*-
"""
后台采集调度。

一个常驻线程负责采集账号、比对 CF 点、写快照与 24 小时存档、触发 Webhook；
另有一条独立的“保活心跳”时间线，定期用各账号 Cookie 访问活动页。

两种采集方式（两个独立开关，可以同时开启）
------------------------------------------
* 实时采集（settings.realtime_enabled）
    按 poll_interval 循环轮询，只在 CF 点发生变化时推送。
* 固定采集（settings.fixed_enabled）
    每天 0 点整采集一次，并把当天结果写进 daily_points（每账号每天一条），
    形成「每 24 小时的 CF 点」存档；这一轮不发逐账号变动通知。
    在此基础上还有一个每日通知（settings.notify_on_digest）：在你选定的小时
    （默认 08:00）发一条汇总，对比「昨天同小时」与「今天」两个相隔 24 小时的
    采集值；没有 24 小时前的数据时，退回账号录入时的 CF 点作为基线。
保活心跳与采集方式无关，始终按 keepalive_* 配置独立运行。

设计要点
--------
* 单线程串行：账号之间加 1.2~3 秒随机停顿，模拟真人切换，不做并发轰炸。
* 抖动：轮询、固定采集与心跳周期都乘一个随机系数（默认 ±15%），避免固定节奏被识别。
* 失败降速：Cookie 失效后不再按原频率打，改为 ≥30 分钟才探一次，
  防止无效高频请求把 IP / 账号拉进风控，那样连换新 Cookie 都会失败。
* 可重入保护：接口触发的“立即刷新”和后台线程不会同时查同一个账号。
"""

import math
import random
import threading
import time
from datetime import datetime, timedelta

import cf_client
import db
import webhook


def _to_int(value, default=None):
    if value is None:
        return default
    text = str(value).replace(",", "").replace(" ", "").strip()
    if text == "":
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def _clamp(value, lo, hi, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _jitter(seconds, ratio):
    """给周期加随机抖动，返回实际等待秒数。"""
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        r = 0.0
    r = max(0.0, min(0.5, r))
    return seconds * (1 + random.uniform(-r, r))


# ---------------------------------------------------------------- 采集方式
# 采集方式相关的小工具都放在模块级，app.py 校验配置、生成测试推送时复用同一套
# 判断，避免前后端出现两种「开关 / 小时」的解读。

# 固定采集：每天 24 小时制的 0 点整跑一轮，写下当天的 24 小时存档
FIXED_COLLECT_HOUR = 0
FIXED_COLLECT_MINUTE = 0
# 固定采集每日通知的默认小时（早上 8 点）
DEFAULT_NOTIFY_HOUR = 8

# 「所在大区」查不到时的重试间隔：账号还没绑定大区会一直失败，
# 这里按 6 小时退避一次，免得每轮采集都多打一个接口。
AREA_RETRY_SECONDS = 6 * 3600

STATUS_TEXT = {
    "ok": "正常",
    "expired": "Cookie 失效",
    "bind": "未绑定大区",
    "error": "采集失败",
    "busy": "查询繁忙",
    "missing": "账号不存在",
    "unknown": "待检测",
    "disabled": "已停用",
}


def _flag(settings, key, default="0"):
    """把配置里的字符串开关读成 bool。"""
    value = settings.get(key)
    if value is None:
        value = default
    return str(value).strip() == "1"


def realtime_enabled(settings):
    """实时采集是否开启（缺省开启，兼容只配置了 poll_interval 的旧库）。"""
    return _flag(settings, "realtime_enabled", "1")


def fixed_enabled(settings):
    """固定采集是否开启（缺省关闭）。"""
    return _flag(settings, "fixed_enabled", "0")


def fixed_notify_enabled(settings):
    """固定采集的每日通知：固定采集本身开着，并且通知开关也开着。"""
    return fixed_enabled(settings) and _flag(settings, "notify_on_digest", "1")


def fixed_notify_hour(settings):
    """每日通知发出的小时，非法值一律回落到默认的 8 点。"""
    try:
        hour = int(float(str(settings.get("fixed_notify_hour", DEFAULT_NOTIFY_HOUR)).strip()))
    except (TypeError, ValueError):
        hour = DEFAULT_NOTIFY_HOUR
    return max(0, min(23, hour))


def next_at_clock(hour, minute, now=None):
    """
    下一次 HH:MM 的时间戳（epoch 秒）。

    固定采集（每天 0 点）与每日通知（选定小时）都用它排期。
    只在“今天 / 明天”两天的候选里取最小值，因此最多向前看 24 小时；
    留 5 秒余量，避免同一分钟内反复触发。
    """
    now = time.time() if now is None else now
    base = datetime.fromtimestamp(now)
    best = None
    for offset in (0, 1):
        day = base + timedelta(days=offset)
        ts = datetime(day.year, day.month, day.day, int(hour), int(minute)).timestamp()
        if ts > now + 5 and (best is None or ts < best):
            best = ts
    return best


def _day_str(ts=None):
    """时间戳所在的日期 "YYYY-MM-DD"，固定采集用它给每天的存档打标签。"""
    return datetime.fromtimestamp(time.time() if ts is None else ts).strftime("%Y-%m-%d")


def _status_text(status):
    return STATUS_TEXT.get(status, status or "未知")


def _delta_note(before, after):
    """汇总里用的变动后缀：持平 / (+44) / (-44)。"""
    if before is None or after is None:
        return ""
    diff = after - before
    if diff == 0:
        return "（持平）"
    return "（%s）" % ("+%d" % diff if diff > 0 else str(diff))


def build_daily_digest(items, hour=None, now=None):
    """
    把「固定采集」的 24 小时对比结果拼成一条每日通知。

    items 每项由 Monitor.daily_items() 产出：
        {"account", "ok", "today", "base", "base_source", "status", "message"}
        today       通知前刚采集到的真实值（「今天 H 点」）
        base        24 小时前的对比值；缺失时退回账号录入时的 CF 点
        base_source 24h / daily / first（退回录入时）/ none

    hour 用于正文里的统计区间文案（昨天 HH:00 → 今天 HH:00），
    与「设置里选的小时」保持一致，读起来就是用户配置的那段时间。

    合计口径与以前保持一致：只累加成功的账号；有账号算不出基线时
    放弃合计变化，不硬凑一个会误导人的差值。
    到点推送与「采集设置 → 固定采集 → 测试Webhook」共用这一段文案，
    改格式只需要改这里。
    """
    now = time.time() if now is None else now
    hour = DEFAULT_NOTIFY_HOUR if hour is None else int(hour)
    span = "%s %02d:00 → %s %02d:00" % (
        datetime.fromtimestamp(now - 86400).strftime("%m-%d"), hour,
        datetime.fromtimestamp(now).strftime("%m-%d"), hour)

    lines = []
    total = 0          # 今日合计
    before_total = 0   # 同一批账号 24 小时前的合计
    scored = 0         # 真正计入合计的账号数
    comparable = True  # 有账号缺基线时置 False，此时放弃算合计变化
    ok_count = 0

    for item in items:
        account = item.get("account") or {}
        name = account.get("name") or "未命名账号"
        if not item.get("ok"):
            lines.append("%s：%s｜%s" % (name, _status_text(item.get("status")),
                                        str(item.get("message") or "无详情")[:80]))
            continue

        ok_count += 1
        point = item.get("today")
        base = item.get("base")
        note = _delta_note(base, point)
        if item.get("base_source") == "first":
            # 没有 24 小时前的数据，基线用的是录入时的 CF 点，标注一下避免误读
            note += "｜基线：录入时"
        if point is not None:
            total += point
            scored += 1
            if base is None:
                comparable = False
            else:
                before_total += base
        lines.append("%s：%s%s" % (name, _fmt(point), note))

    delta = (total - before_total) if (comparable and scored) else None
    if delta is None:
        before_total = None
        total_note = ""
    else:
        total_note = _delta_note(before_total, total)

    # message = (
    #     "【CF监控】合计 %s%s\n"
    #     "%s\n"
    #     "——\n"
    #     "统计区间：%s\n"
    #     "成功 %d/%d\n"
    #     "时间：%s"
    # ) % (_fmt(total), total_note, "\n".join(lines), span,
    #      ok_count, len(items), db.now_str())

    message = (
        "【CF监控】合计 %s%s\n"
        "%s\n"
        "——\n" 
        "成功 %d/%d\n"
        "统计区间：%s\n"
        "时间：%s"
    ) % (_fmt(total), total_note, "\n".join(lines),
         ok_count, len(items), span, db.now_str())

    title = "固定采集：%d 个账号 · 合计 %s" % (len(items), _fmt(total))
    return {"title": title, "message": message, "total": total,
            "before_total": before_total, "delta": delta,
            "ok_count": ok_count, "span": span}


def build_change_message(account, before, after, when=None):
    """
    拼一条「CF 点变动」通知：标题 + 正文 + 变动量。

    正式推送（Monitor._notify_change）与「采集设置 → 实时采集 → 测试Webhook」
    共用这一段文案，改格式只需要改这里。调用方只负责提供一组数据：
    正式推送给的是刚采集到的前后值，测试按钮给的是当前账号的真实记录，
    因此测试看到的正文和到点收到的那一条完全同构。

    before / after 为 None 时不硬凑变动量；两者相等（例如账号还没变动过）
    正文写「持平」，不编一个假的 +44。
    """
    name = account.get("name") or "未命名账号"
    role = account.get("role_name") or "-"
    delta = None
    if before is not None and after is not None:
        delta = after - before
    if delta is None:
        sign = ""
    elif delta == 0:
        sign = "持平"
    else:
        sign = "+%d" % delta if delta > 0 else str(delta)

    message = ("【CF点变动】%s\n角色：%s\n%s → %s（%s）\n时间：%s"
               % (name, role, _fmt(before), _fmt(after), sign or "-",
                  when or db.now_str()))
    return {
        "title": "CF点变动：%s %s → %s" % (name, _fmt(before), _fmt(after)),
        "message": message,
        "delta": delta,
        # extra 是给通用 JSON / 模板用的「+44」这类短标签，持平时留空
        "extra": "" if delta in (None, 0) else sign,
    }


class Monitor:

    def __init__(self):
        self._thread = None
        self._stop = threading.Event()
        self._locks = {}
        self._locks_guard = threading.Lock()
        # 三条独立时间线：实时采集 / 每天 0 点固定采集 / 每天选定小时的日报。
        # 关闭的时间线置为 inf，tick 里自然不会触发。
        self.next_realtime_at = math.inf
        self.next_fixed_collect_at = math.inf
        self.next_fixed_notify_at = math.inf
        self.next_keep_at = 0.0
        self.last_poll_at = 0.0
        self.last_digest_at = 0.0
        self.last_keep_at = 0.0
        self.last_activity = ""
        self._last_prune = 0.0
        # 账号 id -> 下次允许再试查「所在大区」的时间戳（失败退避用）
        self._area_retry_at = {}

    # ------------------------------------------------------------ 线程管理
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="cf-monitor", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _lock_for(self, account_id):
        with self._locks_guard:
            if account_id not in self._locks:
                self._locks[account_id] = threading.Lock()
            return self._locks[account_id]

    def _loop(self):
        # 启动后按当前配置排期：实时采集立刻跑一轮（若开着），
        # 固定采集与每日通知则直接等到下一个时间点
        self.reschedule()
        self.next_keep_at = time.time() + 20
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:                     # 线程不能因为单次异常死掉
                self.last_activity = "调度异常：%s" % exc
            self._stop.wait(1.0)

    # ------------------------------------------------------------ 调度
    def reschedule(self, run_now=True):
        """
        按当前配置重算三条时间线的下一次触发时间，配置变更后由接口层调用。

        * 实时采集：run_now=True 时下一轮立刻开始（保存配置 / 新增账号后的即时反馈），
          否则等一个完整周期。
        * 固定采集（每天 0 点）与每日通知（每天选定小时）：永远跳到下一个时间点，
          改配置不会额外提前打接口。
        """
        settings = db.get_settings()
        now = time.time()

        if realtime_enabled(settings):
            if run_now:
                self.next_realtime_at = now
            else:
                interval = _clamp(settings.get("poll_interval"), 20, 86400, 300)
                self.next_realtime_at = now + _jitter(interval, settings.get("jitter", "0.15"))
        else:
            self.next_realtime_at = math.inf

        self.next_fixed_collect_at = self._next_fixed_collect(settings, now)
        self.next_fixed_notify_at = self._next_fixed_notify(settings, now)

    def _next_fixed_collect(self, settings, now):
        """固定采集的下一个 0 点；关闭时返回 inf。"""
        if not fixed_enabled(settings):
            return math.inf
        return next_at_clock(FIXED_COLLECT_HOUR, FIXED_COLLECT_MINUTE, now) or (now + 86400)

    def _next_fixed_notify(self, settings, now):
        """每日通知的下一个选定小时；未开启时返回 inf。"""
        if not fixed_notify_enabled(settings):
            return math.inf
        return next_at_clock(fixed_notify_hour(settings), 0, now) or (now + 86400)

    def tick(self):
        settings = db.get_settings()
        now = time.time()

        if settings.get("monitor_paused") == "1":
            # 暂停期间不跑任何采集，但把时间线维持在「下一次该来的时刻」，
            # 恢复后不会因为攒下的到期任务而集中补跑。
            self.next_realtime_at = now + 3
            self.next_fixed_collect_at = self._next_fixed_collect(settings, now)
            self.next_fixed_notify_at = self._next_fixed_notify(settings, now)
            self.next_keep_at = now + 3
            self.last_activity = "已暂停"
            return

        ratio = settings.get("jitter", "0.15")

        # ---- 实时采集 ----
        if now >= self.next_realtime_at:
            if not realtime_enabled(settings):
                self.next_realtime_at = math.inf
            else:
                self.last_poll_at = now
                self._run_realtime(settings, now, ratio)

        # ---- 固定采集：每天 0 点写 24 小时存档 ----
        if now >= self.next_fixed_collect_at:
            if not fixed_enabled(settings):
                self.next_fixed_collect_at = math.inf
            else:
                self.last_poll_at = now
                self._run_fixed_collect(settings, now)

        # ---- 固定采集的每日通知：选定小时发一条 24 小时对比 ----
        if now >= self.next_fixed_notify_at:
            if not fixed_notify_enabled(settings):
                self.next_fixed_notify_at = math.inf
            else:
                self._run_fixed_notify(settings, now)

        # ---- 保活（与采集方式无关，保持原有逻辑）----
        if settings.get("keepalive_enabled") == "1" and now >= self.next_keep_at:
            ka_interval = _clamp(settings.get("keepalive_interval"), 120, 86400, 900)
            self.next_keep_at = now + _jitter(ka_interval, ratio)
            self.last_keep_at = now
            self._keepalive_all(settings)

        # ---- 每小时清一次历史 ----
        if now - self._last_prune > 3600:
            self._last_prune = now
            try:
                db.prune_snapshots(_clamp(settings.get("history_keep_days"), 1, 3650, 30))
            except Exception:
                pass

    def _run_realtime(self, settings, now, ratio):
        """实时采集：排下一轮并轮询全部账号。"""
        interval = _clamp(settings.get("poll_interval"), 20, 86400, 300)
        self.next_realtime_at = now + _jitter(interval, ratio)
        self._poll_all(settings, interval, notify_change=True)

    def _run_fixed_collect(self, settings, now):
        """
        固定采集：每天 0 点整把全部启用账号采集一次，并把结果写进 daily_points
        （每账号每天一条），作为「每 24 小时的 CF 点」存档与日报基线。

        这一轮不发「CF 点变化」通知——变动提醒归实时采集，固定采集的变化
        统一由每日通知体现；Cookie 失效 / 采集异常仍按各自开关照常提醒。
        失效账号沿用 ≥30 分钟降速（interval 固定传 180），不额外打接口。
        """
        self.next_fixed_collect_at = self._next_fixed_collect(settings, now)
        # 加一点点随机偏移，避免每天 0 点分秒不差地打接口
        if _clamp(settings.get("jitter"), 0, 0.5, 0.15) > 0:
            self.next_fixed_collect_at += random.uniform(0, 30)

        accounts = db.list_accounts(enabled_only=True)
        if not accounts:
            self.last_activity = "固定采集：暂无启用账号"
            return

        day = _day_str(now)
        saved = 0
        for acc in accounts:
            if self._stop.is_set():
                return
            if self._should_skip(acc, 180, settings):
                continue
            result = self.check_account(acc["id"], settings=settings, source="fixed",
                                        notify=True, notify_change=False)
            if result.get("ok") and result.get("cfpoint") is not None:
                db.save_daily_point(acc["id"], day, result["cfpoint"],
                                    _dump(result.get("coins") or {}))
                saved += 1
            cf_client.random_pause()

        self.last_activity = "%s 固定采集完成 %d/%d 个账号" % (
            datetime.now().strftime("%H:%M:%S"), saved, len(accounts))

    def _run_fixed_notify(self, settings, now):
        """
        固定采集的每日通知：到点先采集一轮，再和 24 小时前的 CF 点对比。

        先采集是为了让「今天 H 点」是真实值，而不是昨天 0 点那一份存档——
        与旧版定时采集「到点先查再发」的行为一致；这一轮不推逐账号变动。
        采集完再读库拼通知，所以 expired / error 的账号会以失败行的形式出现。
        """
        self.next_fixed_notify_at = self._next_fixed_notify(settings, now)
        if _clamp(settings.get("jitter"), 0, 0.5, 0.15) > 0:
            self.next_fixed_notify_at += random.uniform(0, 30)

        accounts = db.list_accounts(enabled_only=True)
        if not accounts:
            self.last_activity = "固定采集通知：暂无启用账号"
            return
        self._poll_all(settings, 180, notify_change=False)

        items = self.daily_items(now=now)
        if not items:
            self.last_activity = "固定采集通知：暂无启用账号"
            return

        digest = build_daily_digest(items, hour=fixed_notify_hour(settings), now=now)
        # 日报不属于某一个账号，account_id 传 None，事件日志里按“全部账号”展示。
        # before / delta 是“合计”的前后对比，模板变量 {{before}} {{delta}} 同样有效。
        self._notify("digest", digest["title"], digest["message"], {"id": None, "name": "全部账号"},
                     before=digest["before_total"], after=digest["total"],
                     delta=digest["delta"], settings=settings)
        self.last_digest_at = now
        self.last_activity = "%s 固定采集通知已发送" % datetime.now().strftime("%H:%M:%S")

    def _poll_all(self, settings, interval, notify_change=True):
        """
        串行采集全部启用账号。

        interval      只用于 _should_skip 的失效降速计算
        notify_change 是否推送单账号的 CF 点变化（固定采集传 False，变化并入日报）
        """
        accounts = db.list_accounts(enabled_only=True)
        if not accounts:
            self.last_activity = "暂无启用账号"
            return
        results = []
        for acc in accounts:
            if self._stop.is_set():
                return
            if self._should_skip(acc, interval, settings):
                continue
            result = self.check_account(acc["id"], settings=settings, source="auto",
                                        notify=True, notify_change=notify_change)
            results.append({"account": acc, "result": result})
            cf_client.random_pause()
        self.last_activity = "%s 完成 %d 个账号采集" % (
            datetime.now().strftime("%H:%M:%S"), len(results))

    def _should_skip(self, account, interval, settings):
        """Cookie 失效的账号降速，避免无谓请求。"""
        if account.get("status") != "expired":
            return False
        backoff = max(interval * 10, 1800)
        last = account.get("last_check") or ""
        if not last:
            return False
        try:
            elapsed = (datetime.now()
                       - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            return False
        return elapsed < backoff

    # ------------------------------------------------------------ 单账号采集
    def check_account(self, account_id, settings=None, source="auto", notify=True,
                      notify_change=None):
        """
        查询一个账号并落库。返回 dict：
            {"ok": bool, "cfpoint": int|None, "changed": bool,
             "status": str, "message": str, "duration": float}

        notify         是否允许推送（失效 / 异常 / 恢复走这个开关）
        notify_change  是否允许推送 CF 点变动，默认跟随 notify；
                       固定采集会把它关掉，把变动并入当天的每日通知
        """
        if notify_change is None:
            notify_change = notify
        lock = self._lock_for(account_id)
        if not lock.acquire(blocking=False):
            return {"ok": False, "cfpoint": None, "changed": False,
                    "status": "busy", "message": "该账号正在查询中", "duration": 0}

        started = time.time()
        try:
            settings = settings or db.get_settings()
            account = db.get_account(account_id)
            if not account:
                return {"ok": False, "cfpoint": None, "changed": False,
                        "status": "missing", "message": "账号不存在", "duration": 0}

            timeout = _clamp(settings.get("request_timeout"), 5, 60, 15)
            try:
                result = cf_client.query(account["cookie"], timeout=timeout)
            except cf_client.CFError as exc:
                return self._handle_failure(account, exc, settings, notify, started)
            except Exception as exc:
                err = cf_client.CFError("查询异常：%s" % exc, "error")
                return self._handle_failure(account, err, settings, notify, started)

            return self._handle_success(account, result, settings, notify, notify_change,
                                        started, timeout)

        finally:
            lock.release()

    def _handle_success(self, account, result, settings, notify, notify_change, started,
                        timeout=None):
        coins = result["coins"] or {}
        personal = result["personal"] or {}
        new_point = _to_int(coins.get("cfPoint"))
        prev_point = account.get("cfpoint")
        was_status = account.get("status") or "unknown"
        changed = prev_point is not None and new_point is not None and new_point != prev_point

        fields = {
            "cfpoint": new_point,
            "coins_json": _dump(coins),
            "status": "ok",
            "status_msg": "",
            "fail_count": 0,
            "last_check": db.now_str(),
            "last_ok": db.now_str(),
        }
        if personal.get("roleName"):
            fields["role_name"] = str(personal.get("roleName"))
        if personal.get("lev") not in (None, ""):
            fields["level"] = str(personal.get("lev"))
        if personal.get("regDate"):
            fields["reg_date"] = str(personal.get("regDate"))
        if personal.get("playCnt") not in (None, ""):
            fields["play_cnt"] = _to_int(personal.get("playCnt"), 0)
        if changed:
            fields["last_change"] = db.now_str()
        # 老账号（本功能上线前加的）还没有大区，顺手补一次；失败静默
        area = self._maybe_fill_area(account, timeout)
        if area:
            fields["area"] = area

        db.update_account(account["id"], **fields)
        db.add_snapshot(account["id"], new_point, fields["coins_json"])

        account = dict(account)
        account.update(fields)

        if notify_change and changed:
            delta = new_point - prev_point
            self._notify_change(account, prev_point, new_point, delta, settings)
        elif notify and was_status in ("expired", "error", "bind", "unknown") and prev_point is not None:
            self._notify("recover", "监控已恢复：%s" % account["name"],
                         "【监控恢复】%s\nCookie 已恢复正常，当前 CF点 %s。\n时间：%s"
                         % (account["name"], _fmt(new_point), db.now_str()),
                         account, after=new_point, settings=settings)

        return {
            "ok": True,
            "cfpoint": new_point,
            "changed": changed,
            "status": "ok",
            "message": "查询成功",
            "duration": time.time() - started,
            "coins": coins,
            "personal": personal,
        }

    def _handle_failure(self, account, exc, settings, notify, started):
        fail_count = (account.get("fail_count") or 0) + 1
        was_status = account.get("status") or "unknown"
        if exc.is_expired:
            status = "expired"
        elif exc.kind == "bind":
            status = "bind"
        else:
            status = "error"

        db.update_account(account["id"], status=status,
                          status_msg=str(exc)[:500],
                          fail_count=fail_count,
                          last_check=db.now_str())

        if notify and status == "expired" and was_status != "expired":
            self._notify("expired", "Cookie 已失效：%s" % account["name"],
                         "【Cookie 失效】%s\n原因：%s\n请重新登录活动页，F12 复制 Cookie 后更新该账号。\n时间：%s"
                         % (account["name"], str(exc), db.now_str()),
                         account, settings=settings)

        if notify and status == "error":
            threshold = _to_int(settings.get("error_notify_after"), 3) or 3
            if fail_count >= threshold and (was_status != "error" or fail_count % max(threshold, 1) == 0):
                self._notify("error", "采集连续失败：%s" % account["name"],
                             "【采集异常】%s\n已连续失败 %d 次：%s\n时间：%s"
                             % (account["name"], fail_count, str(exc), db.now_str()),
                             account, settings=settings)

        return {
            "ok": False,
            "cfpoint": account.get("cfpoint"),
            "changed": False,
            "status": status,
            "message": str(exc),
            "kind": exc.kind,
            "duration": time.time() - started,
        }

    # ------------------------------------------------------------ 所在大区
    def _maybe_fill_area(self, account, timeout=None):
        """
        账号还没有「所在大区」时补查一次，查到就返回大区名（由调用方写库）。

        失败一律静默并退避 AREA_RETRY_SECONDS：没绑定大区的账号会一直报
        99998，不能每轮采集都再打一个接口。Cookie 更换后由 app 层把
        area 清空，这里会重新查一次。
        """
        if (account.get("area") or "").strip():
            return ""
        now = time.time()
        account_id = account.get("id")
        if now < self._area_retry_at.get(account_id, 0):
            return ""
        self._area_retry_at[account_id] = now + AREA_RETRY_SECONDS
        try:
            info = cf_client.query_area(account["cookie"],
                                        timeout=_clamp(timeout, 5, 60, 15))
        except Exception:                            # 大区只是附加信息，失败不影响采集
            return ""
        return info.get("area_name") or ""

    def reset_area_backoff(self, account_id):
        """换 Cookie 后清掉大区查询的失败退避，允许立刻重查一次。"""
        self._area_retry_at.pop(account_id, None)

    def refresh_area(self, account_id, timeout=15):
        """
        手动刷新某个账号的所在大区（不查 CF 点、不写快照）。

        返回 {"ok", "area", "kind", "message"}，供「实时预览」里的刷新按钮用。
        """
        account = db.get_account(account_id)
        if not account:
            return {"ok": False, "area": "", "message": "账号不存在"}
        try:
            info = cf_client.query_area(account["cookie"], timeout=timeout)
        except cf_client.CFError as exc:
            return {"ok": False, "area": "", "kind": exc.kind, "message": str(exc)}
        except Exception as exc:
            return {"ok": False, "area": "", "kind": "error", "message": "查询异常：%s" % exc}

        db.update_account(account_id, area=info.get("area_name") or "")
        self._area_retry_at.pop(account_id, None)    # 手动查到了，清掉退避
        return {"ok": True, "area": info.get("area_name") or "",
                "role_name": info.get("role_name") or "", "message": "所在大区已更新"}

    # ------------------------------------------------------------ 保活
    def _keepalive_all(self, settings):
        accounts = db.list_accounts(enabled_only=True)
        timeout = _clamp(settings.get("request_timeout"), 5, 60, 15)
        for acc in accounts:
            if self._stop.is_set():
                return
            if acc.get("status") == "expired":
                continue
            self.keepalive(acc["id"], timeout=timeout)
            time.sleep(random.uniform(1.5, 3.5))
        self.last_activity = "%s 保活心跳完成" % datetime.now().strftime("%H:%M:%S")

    def keepalive(self, account_id, timeout=15):
        account = db.get_account(account_id)
        if not account:
            return {"ok": False, "detail": "账号不存在"}
        ok, detail = cf_client.keepalive(account["cookie"], timeout=timeout)
        db.add_keepalive_log(account_id, "ok" if ok else "fail", detail)
        return {"ok": ok, "detail": detail}

    # ------------------------------------------------------------ 24 小时对比
    def daily_items(self, now=None):
        """
        汇总「固定采集每日通知」所需的账号数据（只读，不采集接口）。

        返回每项：
            {"account", "ok", "today", "base", "base_source", "status", "message"}

        today       账号当前的 CF 点（通知前刚采集过，即「今天 H 点」的真实值）
        base        24 小时前的对比值；取不到时退回账号录入时的 CF 点
        base_source "24h"（24 小时前的采集）/ "daily"（前一天的 24 小时存档）/
                    "first"（退回录入时）/ "none"（都没有）

        正式到点推送和「采集设置 → 固定采集 → 测试Webhook」共用这一份数据，
        测试所见即正式所得。
        """
        now = time.time() if now is None else now
        cutoff = now - 86400
        return [self._daily_item(acc, cutoff)
                for acc in db.list_accounts(enabled_only=True)]

    def _daily_item(self, account, cutoff):
        """
        单个账号的 24 小时对比素材。

        基线按「离 24 小时前最近」的顺序取：
        1. 该时刻之前最近的一次采集（有实时采集时就是昨天同一时刻）；
        2. 前一天的 24 小时存档（固定采集 0 点写的那条）；
        3. 最早的快照 —— 账号录入时就会写一条，等价于「录入时的 CF 点」。
        """
        status = account.get("status") or "unknown"
        point = account.get("cfpoint")
        ok = status == "ok" and point is not None

        base, source = None, "none"
        if ok:
            prev = db.point_before(account["id"], cutoff)
            source = "24h" if prev is not None else "none"
            if prev is None:
                prev = db.get_daily_point(account["id"], _day_str(cutoff))
                source = "daily" if prev is not None else "none"
            if prev is None:
                prev = db.first_point(account["id"])
                source = "first" if prev is not None else "none"
            if prev is not None:
                base = prev.get("cfpoint")

        return {
            "account": account,
            "ok": ok,
            "today": point if ok else None,
            "base": base,
            "base_source": source,
            "status": status,
            "message": "固定采集成功" if ok else (account.get("status_msg") or "尚未成功采集"),
        }

    # ------------------------------------------------------------ 通知
    def _notify_change(self, account, before, after, delta, settings):
        """推一条 CF 点变动通知；文案统一由 build_change_message() 生成。"""
        change = build_change_message(account, before, after)
        self._notify("change", change["title"], change["message"], account,
                     before=before, after=after, delta=delta,
                     settings=settings, extra=change["extra"])

    def _notify(self, event, title, message, account, before=None, after=None,
                delta=None, settings=None, extra=""):
        event_id = db.add_event(account["id"], event, title, message)
        settings = settings or db.get_settings()

        if settings.get("webhook_enabled") != "1":
            db.update_event_push(event_id, "skipped", "Webhook 未启用")
            return False
        flag = {"change": "notify_on_change", "expired": "notify_on_expired",
                "recover": "notify_on_recover", "error": "notify_on_error",
                "digest": "notify_on_digest"}.get(event)
        if flag and settings.get(flag) != "1":
            db.update_event_push(event_id, "skipped", "该类通知已关闭")
            return False

        ctx = webhook.make_context(event, title, message, account=account,
                                   before=before, after=after, delta=delta, extra=extra)
        ok, detail = webhook.send(settings, ctx)
        if ok is None:
            db.update_event_push(event_id, "skipped", detail)
            return False
        db.update_event_push(event_id, "success" if ok else "failed", detail)
        return bool(ok)

    # ------------------------------------------------------------ 状态
    def status(self):
        settings = db.get_settings()
        now = time.time()

        def remain(ts):
            """剩余秒数；时间线关闭（inf）或线程没在跑时返回 None。"""
            if not self.running or math.isinf(ts):
                return None
            return max(0, int(ts - now))

        next_realtime = remain(self.next_realtime_at)
        next_fixed = remain(self.next_fixed_collect_at)
        next_digest = remain(self.next_fixed_notify_at)
        # 「下次采集」= 两条采集时间线里最近的一次，前端倒计时直接用
        collects = [v for v in (next_realtime, next_fixed) if v is not None]

        return {
            "running": self.running,
            "paused": settings.get("monitor_paused") == "1",
            "realtime_enabled": realtime_enabled(settings),
            "fixed_enabled": fixed_enabled(settings),
            "fixed_notify_enabled": fixed_notify_enabled(settings),
            "fixed_notify_hour": fixed_notify_hour(settings),
            "fixed_collect_hour": FIXED_COLLECT_HOUR,
            "poll_interval": _to_int(settings.get("poll_interval"), 300),
            "keepalive_enabled": settings.get("keepalive_enabled") == "1",
            "keepalive_interval": _to_int(settings.get("keepalive_interval"), 900),
            "next_realtime_in": next_realtime,
            "next_fixed_collect_in": next_fixed,
            "next_digest_in": next_digest,
            "next_collect_in": min(collects) if collects else None,
            "next_poll_in": min(collects) if collects else None,   # 兼容旧字段
            "next_keep_in": max(0, int(self.next_keep_at - now)) if self.running else None,
            "last_poll_at": _fmt_time(self.last_poll_at),
            "last_digest_at": _fmt_time(self.last_digest_at),
            "last_keep_at": _fmt_time(self.last_keep_at),
            "last_activity": self.last_activity,
        }


def _dump(obj):
    import json
    try:
        return json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _fmt(value):
    if value is None:
        return "-"
    try:
        return "{:,}".format(int(value))
    except (TypeError, ValueError):
        return str(value)


def _fmt_time(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


# 全局单例
monitor = Monitor()
