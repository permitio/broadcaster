# Security policy

## Supported versions

Permit.io maintains the `permit-broadcaster` fork. Security fixes target the `master` branch
and the latest stable minor series of [permit-broadcaster on PyPI][package]. Please tell us
if an older version is affected, too.

## Report a vulnerability

Use [GitHub’s private reporting form][report] for this repository. If the form is unavailable,
email <support@permit.io>. Keep vulnerability details out of public pull requests and discussions.

Please include the following information in your report.

- The package version or commit, Python version and operating system.
- The affected backend, broker version and any settings needed to reproduce the issue.
- A minimal example using synthetic data, the expected behavior and the observed impact.

Remove credentials, broker URLs, private hostnames, channel names and message contents from
logs. If a credential was exposed, contact its owner immediately to rotate it. Include only
the affected file, line and commit in your report.

## Disclosure timeline

We respond within 7 calendar days of receiving your report. We provide a fix or publish a
security advisory within 90 days of receiving the report. We coordinate disclosure with you
and ask you to keep details private until the agreed date.

[package]: https://pypi.org/project/permit-broadcaster/
[report]: https://github.com/permitio/broadcaster/security/advisories/new
