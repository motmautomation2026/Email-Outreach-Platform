-- Count a mailbox's minimum spacing from now instead of from `marker_ms`, the time
-- the calling send last set. reserve.lua starts it when the turn is granted, but the
-- email goes out later (token refresh, connection, attachments).
--
-- KEYS[i]     = one spacing key per policy
-- ARGV[1]     = now_ms
-- ARGV[2]     = marker_ms
-- ARGV[2 + i] = that policy's spacing in seconds
--
-- Returns 1, or 0 (nothing changed) if another send was granted the turn meanwhile.
-- Only a grant can put a key a whole spacing past the marker; a smaller difference is
-- the rate controller having rebuilt this send's own marker.

local now_ms = tonumber(ARGV[1])
local marker_ms = tonumber(ARGV[2])

for i, key in ipairs(KEYS) do
    local current = tonumber(redis.call('GET', key))
    if current and current >= marker_ms + tonumber(ARGV[2 + i]) * 1000 then
        return 0
    end
end
for i, key in ipairs(KEYS) do
    redis.call('SET', key, ARGV[1], 'EX', tonumber(ARGV[2 + i]) * 2)
end
return 1
