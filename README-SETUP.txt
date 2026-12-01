# SimCord + GitHub Actions starter

Copy the contents of this folder into the ROOT of your `experimental` branch.

Included:
- `requirements-test.txt`: SimCord's pytest integration.
- `.github/workflows/tests.yml`: runs tests on pushes and pull requests targeting `experimental`, or manually via Actions.
- `tests/test_setup.py`: checks that the testing and bot packages are installed.

Important:
- Your repository must already have `requirements.txt` containing the bot's normal dependencies (`discord.py` and `flask`).
- This is only the testing-system starter. The initial test checks package installation; it does not yet test election behavior.
- Before adding tests that import the bot, make its module safe to import without starting Flask or connecting to Discord.
- Do not merge the whole experimental branch into `main` just to add testing. Merge only the test infrastructure if/when you want it on main, and review all bot-code changes separately.
