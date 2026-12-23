# CHANGELOG

## Unreleased

- **Breaking:** Processors now fetch their runs from LAREX. Declare Actions with `Processor` and definitions with `version: 2`, connect once with `larex-action connect`, and start the processor with `larex-action run`. This needs a LAREX version with connected processors.
- **Breaking:** Remove `larex_actions.fastapi`, the `fastapi` extra, `DispatchVerifier`, `NonceStore`, `DispatchVerificationError`, and the preflight and parameter-value request models. LAREX no longer sends requests to processors, so dispatch secrets and public addresses are gone.
- Send heartbeats during the whole run from the SDK, independently of the handler.
- Treat `401`, `403`, and `404` answers that don't come from LAREX as an outage and retry them, because a reverse proxy sends them while LAREX restarts.
- Retry `pull_input()` and file downloads until LAREX's heartbeat timeout has passed since the last successful heartbeat, like result uploads but with at least three attempts, instead of three attempts in total, and log a warning at most once a minute while retrying. `RetryPolicy(read_attempts=...)` now defaults to `None` and still sets a fixed number of attempts; `read_attempts=3` restores the previous behavior.
- Fix an `OverflowError` after 1,024 retries of one operation, reachable with `heartbeat_failure_grace=math.inf` or a long `result_window`.

- Warn about the deprecated `result_max_attempts`, `result_retry_backoff`, and `result_retry_max_backoff` arguments with a `FutureWarning` that Python shows by default and that points at the caller's line, also when they are passed to `ActionClient.from_dispatch(...)`.

- Remove the `/ready` route. LAREX never polled it, and dispatches beyond `max_concurrent_runs` are queued rather than refused.

- Add `RetryPolicy`, passed as `retry=` to `ActionClient` and `ActionClient.from_dispatch(...)`, for all retry and failure-tolerance settings. `result_max_attempts`, `result_retry_backoff`, and `result_retry_max_backoff` are deprecated and still apply.
- Retry heartbeats, `pull_input()`, and file downloads on connection failures and transient HTTP responses, three attempts each; heartbeats use a 15-second request timeout (`RetryPolicy.heartbeat_request_timeout`).
- Retry result uploads with waits of at most 30 seconds until LAREX's heartbeat timeout has passed since the last successful heartbeat, instead of four attempts, and log a warning at most once a minute while retrying. `RetryPolicy(result_window=...)` sets a fixed window instead, and `heartbeat_failure_grace=math.inf` waits until LAREX answers.
- Raise `ResultSubmissionError` when LAREX answers a result upload with a failed run, instead of treating the results as delivered.
- Let `check_cancelled()` reuse a heartbeat younger than `cancel_check_interval` (default one second) instead of sending one per call; `run_subprocess` cancellation polling follows the same interval.
- Let `check_cancelled()` and running `heartbeat()`/`log()` calls log and continue when LAREX is unreachable or answers with a transient error, raising only after LAREX's heartbeat timeout (`heartbeatTimeoutSeconds` from the dispatch, 30 minutes when LAREX does not send it, overridable with `RetryPolicy.heartbeat_failure_grace`) without a successful heartbeat. Heartbeats with a run report, failure reports, and cancellation acknowledgements still raise.
- Add `retry=` to `create_larex_action_app` to pass a `RetryPolicy` without a custom `client_factory`.
- Add `seconds_since_last_heartbeat` to `ActionClient` and `ActionContext` so processors can react to an outage before the SDK raises.

- Reject a second image with the same page and variant in `ResultBuilder` and `ResultManifest`. One page can return several image variants, such as binary and grayscale.

- Add `ParameterChoice.default` so a parameter value provider can mark the choice LAREX preselects. The flag is only sent when the discovery request announces `capabilities.parameterChoiceDefaults`, so older LAREX versions are unaffected.

- Accept XML-only `EVALUATION` items when `inputRequirements.images.level` is `OPTIONAL` or `NONE`; training items still require images.
- Expose optional detected image type metadata and accepted image types; validate constrained inputs without changing protocol version 1.

- Support `INTEGRATION` dispatches and inputs on projects/editor selections or datasets.
- Validate image-only, XML-only, and combined integration inputs without mandatory dataset splits.
- Reject integration result files, reports, and incremental submissions locally; reuse status/message callbacks.

<!-- version list -->

## v0.30.0 (2026-11-24)

### Bug Fixes

- **client**: Stop the retry backoff from overflowing after 1,024 attempts
  ([`cd52696`](https://github.com/OCR4all/larex-action-sdk/commit/cd52696a5ee9eea474154a4116deb5e6c25bdd91))

### Features

- **client**: Retry input pulls and downloads until LAREX's heartbeat timeout has passed
  ([`ba10a80`](https://github.com/OCR4all/larex-action-sdk/commit/ba10a800bac1ef8a495103c6e08b0e10a1468eed))


## v0.29.1 (2026-11-19)

### Bug Fixes

- **client**: Show deprecated retry argument warnings at the caller's line by default
  ([`0b5e88e`](https://github.com/OCR4all/larex-action-sdk/commit/0b5e88e1bd8f98b262e38f5b41f0a39c3b39f4d5))


## v0.29.0 (2026-11-19)

### Features

- Retry result uploads until LAREX's heartbeat timeout has passed
  ([`b73798f`](https://github.com/OCR4all/larex-action-sdk/commit/b73798f36dcd8199fc3734f9cd0e1fbf52713ba9))


## v0.28.0 (2026-11-19)

### Features

- **client**: Expose seconds_since_last_heartbeat and accept a RetryPolicy in the FastAPI app
  ([`e40a664`](https://github.com/OCR4all/larex-action-sdk/commit/e40a66453300c50313b8a6edfa876001b59459b4))


## v0.27.0 (2026-11-19)

### Documentation

- Move the guide to the LAREX documentation and trim the README
  ([`471bfd2`](https://github.com/OCR4all/larex-action-sdk/commit/471bfd25ebb0e5f6f68b7d11d5eeffa05757b751))

### Features

- **client**: Derive the heartbeat failure grace from heartbeatTimeoutSeconds
  ([`aaeb157`](https://github.com/OCR4all/larex-action-sdk/commit/aaeb157f0b8fb7aafd2b797aaf668cb494aff1b5))

- **client**: Retry and tolerate LAREX outages via RetryPolicy
  ([`77fbff5`](https://github.com/OCR4all/larex-action-sdk/commit/77fbff549f5e6399e42ce1795c623faac0aed000))


## v0.26.0 (2026-11-17)

### Features

- **fastapi**: Remove /ready route
  ([`e393a13`](https://github.com/OCR4all/larex-action-sdk/commit/e393a13f5b90f736fb3bfd11ffdde916057af014))


## v0.25.0 (2026-11-11)

### Features

- **results**: Reject duplicate image variants per page
  ([`6540b8f`](https://github.com/OCR4all/larex-action-sdk/commit/6540b8f75be133b803393debea4d7b26f5f4ebc2))


## v0.24.1 (2026-11-10)

### Bug Fixes

- **client**: Enforce the run_subprocess timeout
  ([`92aedf1`](https://github.com/OCR4all/larex-action-sdk/commit/92aedf16b011abf26a7cb143414c5ce7e9776b62))

- **security**: Keep nonces for the whole timestamp validity window
  ([`9007657`](https://github.com/OCR4all/larex-action-sdk/commit/9007657b2757fd83a1db4dd95c269209677daa4b))

- **security**: Stop treating public IPv6 hosts as local
  ([`f35846b`](https://github.com/OCR4all/larex-action-sdk/commit/f35846b5bebfd4d36660ce1a4089d47f0f9a70e3))

- **verifier**: Reject non-ASCII signature headers with 401
  ([`c2e226b`](https://github.com/OCR4all/larex-action-sdk/commit/c2e226ba749a298f6e63bb6972606f6e0c438d88))

### Testing

- **client**: Wait for the subprocess before cancelling it
  ([`3c1b91d`](https://github.com/OCR4all/larex-action-sdk/commit/3c1b91d95cb1f899af8411557461cb0b66b3bf57))


## v0.24.0 (2026-11-10)

### Features

- **parameters**: Let providers mark default choices
  ([`3f6193a`](https://github.com/OCR4all/larex-action-sdk/commit/3f6193a40b36cc8d48518b26b63714a3cada4415))


## v0.23.0 (2026-11-03)

### Chores

- Run ruff format
  ([`93bab26`](https://github.com/OCR4all/larex-action-sdk/commit/93bab26dae9a06bcfa20f97e21ba37f488dec038))

### Features

- **inputs**: Accept XML-only evaluation items
  ([`adac48f`](https://github.com/OCR4all/larex-action-sdk/commit/adac48fcbacc650601fa1ffd444ee51d51a715d2))


## v0.22.0 (2026-11-02)

### Features

- **context**: Remove ActionContext.step()
  ([`952eba1`](https://github.com/OCR4all/larex-action-sdk/commit/952eba149eca850f505627ba2a2adef00718419b))

### Breaking Changes

- **context**: ActionContext.step() is removed. Call ctx.heartbeat(progress_percent, status_message,
  raise_on_cancel=True) before each phase instead.


### Breaking Changes

- Remove `ActionContext.step()`. Call `ctx.heartbeat(progress_percent, status_message, raise_on_cancel=True)` before each phase instead; uncaught exceptions are already reported as failed runs.


## v0.21.0 (2026-10-28)

### Documentation

- Clarify progress reporting and fix processor example
  ([`3fde495`](https://github.com/OCR4all/larex-action-sdk/commit/3fde495e3ed92ea3f9391024d931177634a6a3bf))

### Features

- **inputs**: Add image type metadata and validation
  ([`93bf03d`](https://github.com/OCR4all/larex-action-sdk/commit/93bf03dd0bc6536c213ceffff049dfc242f55736))


## v0.20.0 (2026-10-13)

### Features

- Simplify incremental page result reporting
  ([`a17bae5`](https://github.com/OCR4all/larex-action-sdk/commit/a17bae558871f5b99d0b0dd678bbbce0641315cf))

### Breaking Changes

- Submit_page_results no longer accepts outcome. Use page_status, reason, and warnings instead.


## v0.19.0 (2026-10-13)


## v0.18.0 (2026-10-13)


## v0.17.0 (2026-10-13)


## v0.16.0 (2026-10-12)

### Features

- **sdk**: Support integration actions on projects and datasets
  ([`d24aa50`](https://github.com/OCR4all/larex-action-sdk/commit/d24aa50c40829f478baaf5a74b4b3538efc1d04e))


## v0.15.0 (2026-10-08)

### Features

- Support dataset training and evaluation actions
  ([`e165e3b`](https://github.com/OCR4all/larex-action-sdk/commit/e165e3b5369cdc7a1c7e4c190b3000f7ab52f414))


## v0.14.0 (2026-09-01)


## v0.13.0 (2026-08-31)

### Chores

- **release**: Add release helper
  ([`7ef5dae`](https://github.com/OCR4all/larex-action-sdk/commit/7ef5dae32cf88d110762a4e1f9dc2e6bf6c52838))

- **release**: Adopt python semantic release
  ([`1747503`](https://github.com/OCR4all/larex-action-sdk/commit/1747503a006710890fad00b168a1233b1a606860))

### Features

- **client**: Add transport-level debug logging
  ([`1b6543c`](https://github.com/OCR4all/larex-action-sdk/commit/1b6543c9349b9ab16ec1cbca53ad50f0055ab4d4))


## v0.12.0 (2026-08-26)

### Features

- Expose action input requirements
  ([`a89e67c`](https://github.com/OCR4all/larex-action-sdk/commit/a89e67c96788f5bc9430c2b18f5a568171eb67db))


## v0.11.0 (2026-07-23)

### Chores

- Bump version to 0.11.0
  ([`a44ff20`](https://github.com/OCR4all/larex-action-sdk/commit/a44ff206614101575c824b4a85b6306afe48df84))

- Fix formatting
  ([`7cfd9dc`](https://github.com/OCR4all/larex-action-sdk/commit/7cfd9dcdd9c1afae0231ce0e27a4f80cb7c77f80))

### Features

- **client**: Expose result callback error details
  ([`46433e1`](https://github.com/OCR4all/larex-action-sdk/commit/46433e13cf529aed443d69a826a015a14503b84b))

- **fastapi**: Add authenticated processor preflight
  ([`a9945c7`](https://github.com/OCR4all/larex-action-sdk/commit/a9945c72fe95a63ad79f5a201449ecc39a87f69e))


## v0.10.1 (2026-07-22)

### Chores

- Bump version to 0.10.1
  ([`144726f`](https://github.com/OCR4all/larex-action-sdk/commit/144726f899577b12031466d9fd65af2989a4bfd7))

- **deps**: Bump fastapi to 0.139.2
  ([`79655b1`](https://github.com/OCR4all/larex-action-sdk/commit/79655b11d70f18691b5766e1d025fff979472d82))


## v0.10.0 (2026-07-22)

### Features

- **results**: Support arbitrary custom file outputs
  ([`a54a727`](https://github.com/OCR4all/larex-action-sdk/commit/a54a7274c14ecb8afed0ff24d3d6b7735d307501))


## v0.9.0 (2026-07-16)

### Chores

- Bump version to 0.9.0
  ([`ad16f9f`](https://github.com/OCR4all/larex-action-sdk/commit/ad16f9f4a00bea64dea7b582124d5c080f351672))

### Features

- Add resilient result delivery and processor concurrency
  ([`211829e`](https://github.com/OCR4all/larex-action-sdk/commit/211829e63ba344dba6d53cda76cf65fe2e299f6b))


## v0.8.0 (2026-07-16)

### Features

- Add incremental page result submissions
  ([`92f89ee`](https://github.com/OCR4all/larex-action-sdk/commit/92f89ee7069fce9d6cdd909efa5ef4e1cb1ebfaa))


## v0.7.0 (2026-06-19)

### Chores

- Bump version to 0.7.0
  ([`d253cf9`](https://github.com/OCR4all/larex-action-sdk/commit/d253cf9f77149f25ce5d6c6769fe6f8f72f7089a))

### Features

- **fastapi**: Add support for configurable route prefixes and update documentation
  ([`ab7c61d`](https://github.com/OCR4all/larex-action-sdk/commit/ab7c61d108a3ef2f0306543ad4c494b8535937ac))


## v0.6.0 (2026-06-03)

### Chores

- Bump version to 0.6.0
  ([`fb4e921`](https://github.com/OCR4all/larex-action-sdk/commit/fb4e9214f1c4f9f8580e787477234a7eff7c3fb9))

- Remove pytest-asyncio from runtime dependencies
  ([`a3dd73c`](https://github.com/OCR4all/larex-action-sdk/commit/a3dd73c8d0c3c0c4de68cd3cf26a5a09b6081bb8))

### Code Style

- Fix formatting in heartbeat status assertion
  ([`f385728`](https://github.com/OCR4all/larex-action-sdk/commit/f38572830f7f1b75aa8197f478ffef3b0008800a))

### Features

- Add cooperative cancellation support to action processors
  ([`271a047`](https://github.com/OCR4all/larex-action-sdk/commit/271a0472f20fd84203a36f68201067b9d69f003d))

### Refactoring

- Simplify cancellation handling in action client
  ([`39cb085`](https://github.com/OCR4all/larex-action-sdk/commit/39cb08530dd595e83235ae5da38aef75e1b16c02))

- **models**: Reuse target selection schema for action input and dispatch
  ([`9ebcb45`](https://github.com/OCR4all/larex-action-sdk/commit/9ebcb459e4656b0943376066e8e6de6d0a8e22f8))


## v0.5.0 (2026-05-19)

### Chores

- Bump version to 0.5.0
  ([`13fe06b`](https://github.com/OCR4all/larex-action-sdk/commit/13fe06bd2c9274680aaa9e1194cc9268cdf853a9))

### Refactoring

- Simplify action target models by removing region and text line details
  ([`c3a906c`](https://github.com/OCR4all/larex-action-sdk/commit/c3a906c5d7a836621e6f8a7993db8b52511b17ae))


## v0.4.0 (2026-05-19)

### Chores

- Bump version to 0.4.0
  ([`51841c7`](https://github.com/OCR4all/larex-action-sdk/commit/51841c72a0fea82eaba0f3e704ad9d5f8f311b0c))

### Refactoring

- Remove image cropping helpers from sdk
  ([`1561248`](https://github.com/OCR4all/larex-action-sdk/commit/156124808e1d25028bbc629f0489f47885cd5f12))


## v0.3.0 (2026-05-19)

### Features

- Add image processing utilities and update dependencies to support bounding box and image cropping
  operations
  ([`b06b771`](https://github.com/OCR4all/larex-action-sdk/commit/b06b7716b7a18abb8f2ea2e14dd1504aefaae1eb))


## v0.2.0 (2026-05-13)

### Features

- Add support for target-specific results and patches
  ([`ee9a8d8`](https://github.com/OCR4all/larex-action-sdk/commit/ee9a8d8eca9890af0efa25d4f8c4f65ced2c0d9e))


## v0.1.5 (2026-05-13)

### Bug Fixes

- **security**: Harden dispatch replay and body limits
  ([`4b171ea`](https://github.com/OCR4all/larex-action-sdk/commit/4b171eafa08c0a5a703d9d2a40a7d60eb97ba98d))

### Chores

- Release 0.1.5
  ([`8aa3fba`](https://github.com/OCR4all/larex-action-sdk/commit/8aa3fba2ebba814c6581fbb1b249b193c6b99427))


## v0.1.4 (2026-05-13)

### Chores

- Format cody style
  ([`69b4e1b`](https://github.com/OCR4all/larex-action-sdk/commit/69b4e1b825c96fe22be40fd9cc5e2f10643d420f))

- Set version to 0.1.4
  ([`2106f24`](https://github.com/OCR4all/larex-action-sdk/commit/2106f2429496293d03efc94f8cd96a767c62721d))

### Features

- **security**: Enforce strict URL validation for LAREX callbacks and downloads
  ([`01837b5`](https://github.com/OCR4all/larex-action-sdk/commit/01837b518b3da866d9074329de6fd3ec5fcafb46))


## v0.1.3 (2026-05-08)

### Features

- Refine action protocol helpers
  ([`e369b70`](https://github.com/OCR4all/larex-action-sdk/commit/e369b70ce982cece9b6ea100f6a4b8dd0ad566f0))


## v0.1.2 (2026-05-08)

### Chores

- Bump version to 0.1.2
  ([`70655e5`](https://github.com/OCR4all/larex-action-sdk/commit/70655e55f62401ac82992b9063743cf51365dc0e))

### Refactoring

- Make `variant` field optional in `ResultBuilder` and related models
  ([`d78627d`](https://github.com/OCR4all/larex-action-sdk/commit/d78627d94b0a47652e145c08611fa81a80079795))


## v0.1.1 (2026-05-08)

### Bug Fixes

- Add threading lock to avoid race condition/replay attack during nonce check
  ([`be1dff6`](https://github.com/OCR4all/larex-action-sdk/commit/be1dff69f14961e67190401d931d7509df9d80b2))

- Make dispatch secret private variable
  ([`7287100`](https://github.com/OCR4all/larex-action-sdk/commit/7287100be516bc53a0f419d7f95d3a708b08c3f1))

- **security**: Harden dispatch verification replay checks
  ([`2426d12`](https://github.com/OCR4all/larex-action-sdk/commit/2426d120111db99bfaf9a1191a262ff9c9d29f18))

### Chores

- Update .gitignore
  ([`69d81c2`](https://github.com/OCR4all/larex-action-sdk/commit/69d81c20718b7043fa7a22312e102b4a0ca3bf38))

- Update lockfile for 0.1.1 release
  ([`54a4e50`](https://github.com/OCR4all/larex-action-sdk/commit/54a4e509b6d5f7e8b41221e214ab3bfb12c83e73))

### Continuous Integration

- Configure trusted publishing workflow
  ([`c1e6b1c`](https://github.com/OCR4all/larex-action-sdk/commit/c1e6b1cba4e6af5d877fd2885626057f88672b89))

### Features

- **client**: Expose result upload helper on action context
  ([`81749a3`](https://github.com/OCR4all/larex-action-sdk/commit/81749a386198ea0cdc3471ae6956a335c16126dd))

### Refactoring

- Replace untyped strings with Literal type aliases
  ([`1ad4ddb`](https://github.com/OCR4all/larex-action-sdk/commit/1ad4ddba522483f095979139521517123b57aa91))

- Simplify null check in verifier
  ([`f0a4505`](https://github.com/OCR4all/larex-action-sdk/commit/f0a4505a77aa5cd1f0974db66155dc25d794cafd))


## v0.1.0 (2026-05-07)

- Initial Release
