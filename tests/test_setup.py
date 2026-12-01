"""Initial environment checks for the SimCord testing setup.

These checks confirm that the test runner and required packages are installed.
They do NOT yet test election behavior. Real bot tests will be added after the
bot is made safe to import without logging into Discord.
"""

from importlib import metadata


def test_required_packages_are_installed():
    required_distributions = ("pytest", "simcord", "discord.py", "flask")

    for distribution in required_distributions:
        metadata.version(distribution)
