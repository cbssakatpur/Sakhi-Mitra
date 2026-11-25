-- ===========================================================================
-- SCRIPT 1: RENEW LEASE (compare owner token before extending TTL)
-- KEYS[1] = "lock:companion:{companion_id}"
-- ARGV[1] = owner_token (UUID)
-- ARGV[2] = ttl_ms (e.g., 60000)
-- Returns: 1 if renewed, 0 if lock expired or owned by someone else
-- ===========================================================================
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], ARGV[2])
else
    return 0
end

-- ===========================================================================
-- SCRIPT 2: COMPARE-AND-DELETE RELEASE (only owner can release)
-- KEYS[1] = "lock:companion:{companion_id}"
-- ARGV[1] = owner_token (UUID)
-- Returns: 1 if released, 0 if already expired or owned by another call
-- ===========================================================================
-- if redis.call("GET", KEYS[1]) == ARGV[1] then
--     return redis.call("DEL", KEYS[1])
-- else
--     return 0
-- end
