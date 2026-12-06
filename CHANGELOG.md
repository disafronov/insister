## [1.0.1](https://github.com/disafronov/insister/compare/v1.0.0...v1.0.1) (2026-12-06)

### Bug Fixes

* prevent lost projection updates during concurrent writes ([47c22da](https://github.com/disafronov/insister/commit/47c22dab4f93ca665b4a43bf7cfd92c894a98ad3)), closes [#4](https://github.com/disafronov/insister/issues/4)

## 1.0.0 (2026-12-06)

### Features

* initial insister reconciler implementation ([5c2af3c](https://github.com/disafronov/insister/commit/5c2af3c03b7ee722394f5838aa86a8c5d8d87aff))

### Bug Fixes

* avoid Event.set in signal handler shutdown path ([694a8ce](https://github.com/disafronov/insister/commit/694a8ce265b2a634e48ee9d16f65407a801819ae))
* avoid signal-handler lock in shutdown path ([1865daa](https://github.com/disafronov/insister/commit/1865daacd60c0363d34157affdfbc0e20abceabf))
* close review regressions in reconcile and readiness ([adc100f](https://github.com/disafronov/insister/commit/adc100f0f02f2cd0143f892c59c23d23057236fd))
* harden reconciliation failures and readiness ([fe838d3](https://github.com/disafronov/insister/commit/fe838d35a88b1f1e24f05494bb418003d64ec2ba))
* prevent state volume copy-up and log readiness errors ([1c812fc](https://github.com/disafronov/insister/commit/1c812fcc8cd481b887ffd1ece759c182c26e19b4))
* tighten readiness shutdown and sanitize key diagnostics ([b335c89](https://github.com/disafronov/insister/commit/b335c89c11672fbc2d29228e5dcd7ae3ec5a5d8b))

### Code Refactoring

* readme ([78b5d7f](https://github.com/disafronov/insister/commit/78b5d7fa336443c6a68d3b3274edecc9553ee1c4))
