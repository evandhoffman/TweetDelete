# Friction log

Facts about non-obvious tooling, platform, or X UI surprises hit during
development and operation. One entry per problem, committed alongside the fix.
Record what failed, the exact symptom or error, and what resolved it.

## 2026-12-22: X Data Archive splits and reply thread focal articles

- **Symptom:** Large X Data Archives split posts across `tweets.js` and
  `tweets-part1.js` through `tweets-part10.js` (where lexicographic sorting
  puts `part10` before `part2`), and `tweet-headers.js` uses `tweet_id` instead
  of `id_str`. On reply status pages, the first `article[data-testid="tweet"]`
  in the DOM is the parent post rather than the focal reply.
- **Fix:** Sort archive part files numerically (`0, 1, 2, ..., 10`), accept
  `id_str`, `tweet_id`, or `id`, and match the focal `article` via its
  `/status/<tweet_id>` link before clicking the caret menu.
