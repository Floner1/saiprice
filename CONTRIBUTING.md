# Contributing

## Workflow

1. Fork the repository on GitHub and clone your fork.
2. Follow the setup in [README.md](README.md). The tests must pass locally.
3. Make a branch, commit, push to your fork, and open a pull request against `master`.

Keep pull requests small: one change per pull request, so each one can be reviewed in one sitting. A refactor and a feature go in separate pull requests.

## Commit identity

Commit with your GitHub noreply address, not a personal email. On GitHub, turn on Settings > Emails > "Keep my email addresses private", copy the `ID+username@users.noreply.github.com` address shown there, then in your clone:

```bash
git config user.email "ID+username@users.noreply.github.com"
```

## Do not change

- `listings/ml/model.pkl`. It is a pickle, and loading a pickle can run code. A binary diff can't be reviewed, so any pull request that touches it is closed. Only the owner retrains and commits the model.

## Live scraping

Ask the owner before running `scrape_listings`, `scrape_offices` or anything else that requests pages from a listing site. The sites rate-limit and block by IP, and extra crawls can lock out the scheduled one for days. Tests use the saved pages in `testdata/` and need no network.

Never add code that gets around a site's bot check: no headless browser, no faked browser fingerprint, no challenge solving. When a site blocks the scraper, it stops.

## The repository is public

Everything tracked by git is public: code, comments, docstrings, command help text, templates, tests, fixtures, notebooks, documentation, `.gitignore` and commit messages. None of them may contain:

- A pointer to a file that is not in the repository, such as a local notes file or a numbered section of a private document. Write the reason in the comment itself instead.
- A personal email address, a path on your computer, a password, a key or a token.

Files that belong to your own tooling go in `.git/info/exclude`, not `.gitignore`, because `.gitignore` is public.

Read your staged diff and your commit message for these before every commit.
