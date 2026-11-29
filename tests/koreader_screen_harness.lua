-- Usage: lua tests/koreader_screen_harness.lua /path/to/redirected-publisher.lua /temporary/directory
-- Filesystem paths in the publisher must be redirected into that directory.
local source = assert(arg[1])
local root = assert(arg[2])
local installed = root .. "/screen.lua"
local request = root .. "/request"
local ack = root .. "/ack"
local ready = root .. "/ready"
local uptime = root .. "/uptime"
local random = root .. "/random"
local now = 1000
local function write(path, value)
    local f = assert(io.open(path, "w")); f:write(value); f:close()
end
local function read(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local value = f:read("*l"); f:close(); return value
end
local w, h = 1860, 2480
local Screen = {getWidth = function() return w end, getHeight = function() return h end}
local shown, scheduled, shows, closes, dirty = nil, nil, 0, 0, 0
local UI = {}
function UI:scheduleIn(seconds, fn) assert(seconds == 1); scheduled = fn end
function UI:show(widget, mode) assert(mode == "full"); shown = widget; shows = shows + 1 end
function UI:close(widget, mode) assert(widget == shown and mode == "full"); shown = nil; closes = closes + 1 end
function UI:isWidgetShown(widget) return widget == shown end
function UI:setDirty(widget, mode) assert(widget == shown and mode == "full"); dirty = dirty + 1 end
local Widget = {}
function Widget:extend(obj) obj.__index = obj; return setmetatable(obj, {__index=self}) end
function Widget:new(obj) return setmetatable(obj, {__index=self}) end
package.loaded["ui/uimanager"] = UI
package.loaded["ui/widget/widget"] = Widget
package.loaded["ui/geometry"] = {new = function(_, v) return v end}
package.loaded["device"] = {screen = Screen}
package.loaded["ffi/blitbuffer"] = {COLOR_WHITE = 255}
local function tick() write(uptime, tostring(now) .. ".00 0.00\n"); local fn = assert(scheduled); scheduled = nil; fn() end
local token = string.rep("a", 32)
local token2 = string.rep("b", 32)
write(installed, "installed")
write(random, string.rep("b", 16))
local stale = token .. " " .. string.rep("a", 32) .. " 1030\n"
write(request, stale); write(ack, token)
-- Simulate a failed deletion of the stale request on startup.
local remove = os.remove
os.remove = function(path) if path == request then return nil, "denied" end; return remove(path) end
dofile(source)
os.remove = remove
assert(read(request) and not read(ack), "simulate stale request surviving restart")
local generation = assert(read(ready))
assert(generation == string.rep("62", 16))
tick(); assert(not shown and shows == 0, "stale request must not activate overlay")
local function send(id, expiry) write(request, id .. " " .. generation .. " " .. expiry .. "\n") end
send(token, 1030); tick()
assert(shown and shown.modal and shown.covers_fullscreen and read(ack) == token)
local paint_count = 0
shown:paintTo({paintRect=function(_, x, y, width, height, color)
    assert(x == 0 and y == 0 and width == w and height == h and color == 255)
    paint_count = paint_count + 1
end}, 0, 0)
assert(paint_count == 1)
for i = 1, 1000 do assert(shown:onGesture() and shown:onKeyPress() and shown:onKeyRelease() and shown:onKeyRepeat()) end
assert(shows == 1 and closes == 0, "drawing must not close or redraw overlay")
now = 1005; send(token, 1035); tick(); assert(shows == 1 and closes == 0)
w,h = h,w; tick(); assert(dirty == 1 and shown.dimen.w == w and shown.dimen.h == h)
os.remove(request); tick(); assert(not shown and not read(ack) and closes == 1)
send(token2, 1035); tick(); assert(shown and read(ack) == token2)
now = 1035; tick(); assert(not shown and not read(ack) and closes == 2)
send(token2, 1065); tick(); assert(not shown, "expired session cannot resurrect")
local token3 = string.rep("c", 32)
send(token3, 1070); tick(); assert(not shown, "reject future lease")
send(token3, 1065); tick(); assert(shown)
os.remove(installed); tick(); assert(not shown and not read(ack) and not scheduled and closes == 3)
assert(not read(ready))
-- Failed randomness must never install a polling loop or show a modal.
write(installed, "installed"); remove(random)
dofile(source); assert(not scheduled and not shown and not read(ready))
print("KOReader screen Lua harness: PASS")
