DEFAULT_TIMEOUT = 60

# GET requests rejected with one of these error codes are retried: the cloud
# rejects a small share of valid requests with them, at random.
# 1108: "uri path invalid"
GET_RETRY_ERROR_CODES = frozenset({"1108"})
GET_ATTEMPTS = 5
GET_RETRY_DELAY = 0.5  # seconds, multiplied by the attempt number
