# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- **Breaking for unattended deploys.** The make targets that change the AWS account or write
  an environment's settings from it (`preflight`, `check-settings`, `config`, `deploy`,
  `deploy-all`, `stage`, `images`, `deploy-stack`, `deploy-spas`, `cognito-user`, `test-scan`,
  `purge-orphans`, `destroy`) confirm the account before their first AWS operation. A script
  or CI job that runs any of them must pass `CONFIRM_AWS_ACCOUNT=<12-digit id>`, equal to the
  account its credentials resolve to; without it the run refuses before anything is staged.
  On a terminal the id is typed when asked. See the README, *Deploying without prompts*.

Nothing released yet. The first tagged version will describe what it contains here.
