# Security Policy

## Supported Versions

GGE Assistant is a hosted bot: the production instance always runs the latest commit of `main`, and its Docker image is rebuilt on every push and every night. Only that version receives security fixes. If you run your own copy, update it from `main`.

| Version | Supported |
| ------- | --------- |
| Latest `main` (hosted bot) | :white_check_mark: |
| Older commits and forks | :x: |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues, pull requests or the public channels of the support server.**

Report them privately, so they can be fixed before being disclosed:
1. With the **"Report a vulnerability"** button in the Security tab of this repository, if it is available.
2. By private message on Discord to the developer (`hydrocat.d`).

Please include:
- what is affected: a command, a button, the web endpoint, a file;
- the steps to reproduce it;
- the impact, in particular whether another user's or another server's data or settings can be read or changed.

Every report is answered as quickly as possible. You will be told when the fix is deployed, and credited if you wish.

## Scope

**In scope**
- The code in this repository and the hosted bot.
- The web endpoint exposed by the container (`POST /dblwebhook`, `GET /`).
- Reading or changing another user's or server's data or settings.
- Bypassing bans, maintenance mode, owner-only commands, cooldowns or the limits of the radars.
- Secrets or personal data leaking through the code, the logs or the Docker image.

**Out of scope**
- Vulnerabilities in Discord, Top.gg, GGE-Tracker, Empire-API or Goodgame Studios services: report them to their owners.
- Denial of service by sheer volume, spam and social engineering.

## Good-Faith Testing

- Test with your own Discord account and on a server you control.
- Do not access other people's data beyond what is needed to show the problem, and delete anything you obtained.
- Do not degrade the service for other users.

Reports made in good faith within these rules will not lead to a ban.

## Security Measures in Place

- Secrets live only in environment variables (`.env`): they are never committed and never copied into the Docker image.
- The container runs as a non-root user and only exposes the web endpoint.
- Top.gg votes are checked against their signature before any reward is granted.
- Anti-spam cooldowns and per-user or per-command bans apply to slash commands and to buttons.
- Owner commands answer a single Discord account.
- Dependencies are pinned and updated through Dependabot; the CI runs `pip-audit`, a Dockerfile lint and a Trivy scan of the image.
- What data the bot keeps, where, and for how long is described in the Privacy Policy.
