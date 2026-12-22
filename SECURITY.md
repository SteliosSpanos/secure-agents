# Security Policy

## Reporting a vulnerability

Please do not describe a vulnerability in a public issue.

1. Open the repository's **Security** tab and choose **Report a vulnerability**, or use [this link](https://github.com/SteliosSpanos/secure-agents/security/advisories/new).
2. Include the affected component, the steps to reproduce it and the impact you expect.

If private reporting is unavailable, open an issue that only asks for a private contact channel, without any details.

This is a personal project maintained by one person, so responses are best effort. You can expect an acknowledgement, an assessment, and credit in the advisory if you want it. There is no bug bounty.

## Supported versions

Only the latest commit on `main` receives fixes.

## Scope

**In scope:** the code, Terraform and GitHub Actions workflows in this repository.

**Out of scope:** vulnerabilities in AWS or GitHub themselves, and items already listed as open or accepted in the [risk register](docs/threat-model.md#risk-register), unless you can show that the impact is higher than stated.

**Testing rules:** test only against your own deployment. Do not run load tests, access other people's data or test against infrastructure you do not own.

## Security documentation

- [Threat model](docs/threat-model.md): data flows, STRIDE analysis and risk register
- [Security controls](docs/security-controls.md): OWASP mappings and data handling
- [Runbooks](docs/runbooks.md#6-responding-to-a-security-incident): incident response steps
