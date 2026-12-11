# Security Policy

## Supported versions

| Version | Supported |
| --- | --- |
| 0.8.x | Yes |
| 0.7.x | No |
| Older releases | No |

Install the latest supported release before reporting a reproducible issue.

## Security model

relaypass orchestrates user-installed, official headless CLI backends; it is not an operating-system sandbox. Filesystem and process isolation depend on the selected backend's sandbox or permission mode, the working-directory policy, and the host operating system. Review backend permissions before enabling write or execution capabilities.

Only official CLI protocols are supported. Interactive terminal scraping and unofficial provider APIs are outside the trust model. Authentication remains with each official CLI: relaypass does not provide a credential store and must not be configured to persist tokens or passwords. Avoid placing secrets in prompts, logs, issue reports, or test fixtures.

Potential security issues include bypasses of configured path or command policies, unintended credential disclosure, unsafe process invocation, and crossing a backend's declared read-only boundary. Ordinary provider output quality issues are not security vulnerabilities.

## Reporting a vulnerability

Report suspected vulnerabilities privately through [GitHub Security Advisories](https://github.com/YOIMIYA66/relaypass/security/advisories/new). Do not open a public issue or disclose exploit details before maintainers have assessed the report.

Include the affected version, operating system, backend and CLI version, a minimal reproduction, the security impact, and any suggested mitigation. Remove credentials and private data from all attachments. Maintainers will use the advisory thread to coordinate investigation, fixes, and disclosure.
