"""`python -m benchwarden`: the same CLI as the `benchwarden` script."""

from benchwarden.cli.main import app

if __name__ == "__main__":
    app(prog_name="benchwarden")
