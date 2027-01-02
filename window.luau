local snapshot, problem, notice, armed
local busy = false
local function restore()
    local data = tern.json.decode(tern.fs.read(tern.plugin.data .. "/display.json", 1024))
    local minutes = math.ceil((data.resetAt / 1000 - os.time()) / 60)
    if minutes <= 0 or type(data.used) ~= "number" or type(data.percent) ~= "string" then return end
    local left = if minutes >= 1440 then `{math.floor(minutes / 1440)}d{math.floor(minutes / 60) % 24}h`
        elseif minutes >= 60 then `{math.floor(minutes / 60)}h{minutes % 60}m` else `{minutes}m`
    return {summary = data.percent .. "  " .. left, used = data.used, tone = data.tone, resetAt = data.resetAt}
end
local restored, preview = pcall(restore)
if not restored then preview = nil end

local function button(id, label)
    return { id = id, label = label }
end

local function card()
    local s = snapshot
    local rows = {}
    local function add(row) table.insert(rows, row) end
    local sync = {
        id = "sync", text = busy and "更新中…" or (s and s.updated or "未更新"),
        actions = not busy and {button("refresh", "刷新")} or nil,
    }
    if s then add({id = "identity", label = s.plan, text = s.account}) end
    add({id = "official", label = "官方用量", text = "Codex 用量面板 ↗",
        href = "https://chatgpt.com/codex/settings/usage"})
    if notice then add({id = "notice", text = notice, tone = "warn"}) end
    if problem then add({id = "problem", text = problem, tone = "error"}) end
    if not s then
        add(sync)
        return rows
    end
    add({id = "weekly", label = "7d", text = "", chart = {
        kind = "bars", min = 0, max = 1,
        series = {{value = s.used, title = `额度已用 {s.percent}`}},
        marks = {{value = s.elapsed, title = string.format("本周期时间已过 %.1f%%", s.elapsed * 100)}},
    }})
    add({id = "period", label = `·  {s.percent}  ·  {s.reset}  ·`, text = ""})
    local arrow, rate = s.pace:match("^(%S+) (.+)$")
    add({id = "pace", label = arrow, text = rate or s.pace, tone = s.paceTone})
    add({id = "tokens", heading = true, text = "本周期 Token",
        label = s.tokens and (s.tokens.sync or "本机") or nil,
        tone = s.tokens and s.tokens.syncError and "warn" or nil})
    if s.tokens then
        local t = s.tokens
        if t.syncError then
            add({id = "sync-error", label = "同步失败", text = t.syncError, tone = "warn"})
        end
        add({id = "total", label = t.total, text = `{t.requests} 次请求`})
        add({id = "input", label = "非缓存输入", text = t.input})
        add({id = "output", label = "输出", text = t.output})
        add({id = "read", label = "缓存读取", text = t.read})
        if t.write ~= "0" then add({id = "write", label = "缓存写入", text = t.write}) end
        add({id = "hit-rate", label = "缓存命中率", text = t.hitRate})
        add({id = "estimate", label = "已用 / 推算总额", text = s.estimate})
        add({id = "recent", heading = true, text = t.sync and "本机最近 7 天" or "最近 7 天",
            chart = {kind = "bars", min = 0, series = t.days}})
        for i, day in ipairs(t.days) do
            add({id = `day-{i}`, label = day.label, text = ""})
        end
        add({id = "today", label = t.sync and "本机今日消耗" or "今日消耗", text = t.today})
    else
        add({text = "未能读取本机用量", tone = "warn"})
    end
    local canAct = not busy and not problem and not armed
    add({id = "bank", heading = true, text = "Reset Bank", label = s.bank,
        actions = canAct and {button("arm", "重置")} or nil})
    if s.expiry ~= "无" then
        add({id = "expiry", label = s.availability, text = `最近到期：{s.expiry}`})
    end
    if armed then
        add({text = "将消耗 1 次，剩余额度不结转", tone = "warn"})
        add({id = "confirm", text = "重置本周期？", actions = {
            button("cancel", "取消"), button("spend", "确认消耗 1 次"),
        }})
    end
    add(sync)
    return rows
end

tern.chrome.widget("quota", {
    name = "Codex",
    description = "周额度与本机最近 7 天的 Token 消耗",
    icon = "provider-openai",
    styles = {"bar"},
    render = function()
        local s = snapshot or preview
        if s and s.resetAt and s.resetAt <= os.time() * 1000 then
            snapshot, preview, armed, s = nil, nil, nil, nil
        end
        return {
            text = s and ((problem and "旧数据 · " or "") .. s.summary) or (problem and "未连接" or "读取中…"),
            value = s and s.used, tone = problem and "warn" or (s and s.tone), card = card(),
        }
    end,
})

local function update(target, manual)
    if busy then return end
    busy, armed, notice = true, nil, nil
    pcall(tern.kv.set, "lastQuery", tern.now())
    local args = {tern.runtime.os == "windows" and "python.exe" or "python3", "-I", "-B", "-X", "utf8", "meter.py"}
    if target then
        snapshot, preview = nil, nil
        table.insert(args, "redeem")
        table.insert(args, target)
    elseif manual then
        table.insert(args, "refresh")
    end
    tern.chrome.refresh()
    local function failed()
        busy = false
        problem = target and "重置未确认，请先刷新核对" or "读取失败，请检查 OMP 登录或 Python 3"
        tern.chrome.refresh()
    end
    local started = pcall(tern.process.run, args, {timeout_ms = target and 110000 or 40000}, function(r)
        if r.status ~= 0 then failed() return end
        local ok, data = pcall(tern.json.decode, r.stdout)
        if not ok or type(data) ~= "table" then failed() return end
        if data.pending and not target then
            tern.timer(5000, function() busy = false; update() end)
            return
        end
        busy, problem, notice = false, data.error, data.notice
        if data.signedOut then snapshot, preview = nil, nil end
        if not problem then snapshot, preview = data, nil end
        tern.chrome.refresh()
    end)
    if not started then failed() end
end

tern.on("widget_action", function(ev)
    if ev.widget ~= "quota" then return end
    if busy then return true end
    if ev.row == "sync" and ev.act == "refresh" then
        update(nil, true)
    elseif ev.row == "bank" and ev.act == "arm" and snapshot and not problem then
        notice = nil
        if not snapshot.target then
            notice = snapshot.reason
        else
            local pending = {target = snapshot.target, untilMs = tern.now() + 15000}
            armed = pending
            tern.timer(15000, function()
                if armed == pending then armed = nil; tern.chrome.refresh() end
            end)
        end
    elseif ev.row == "confirm" and armed then
        local pending = armed
        armed = nil
        if ev.act == "spend" and tern.now() < pending.untilMs then update(pending.target) end
    end
    tern.chrome.refresh()
    return true
end)

local function poll()
    if not busy and not armed then update() end
    tern.timer(60000, poll)
end
-- A reload discards timers, but the previous VM's child keeps running.
-- Throttle launches across VMs; Python owns the actual cross-process lock.
local ok, last = pcall(tern.kv.get, "lastQuery")
local age = ok and type(last) == "number" and tern.now() - last or math.huge
if age >= 0 and age < 15000 then
    local read, data = pcall(function()
        local entry = tern.json.decode(tern.fs.read(tern.plugin.data .. "/refresh.lock", 262144))
        local now = os.time()
        if now + 1 >= entry.saved and now - entry.saved < 15 and entry.data.resetAt > now * 1000 then
            return entry.data
        end
    end)
    if read and data and not data.error then snapshot, preview = data, nil end
    tern.timer(snapshot and 60000 - age or 5000, poll)
else
    tern.timer(ok and 0 or 1500, poll)
end
