from paver.easy import sh
from paver.tasks import needs, task


@task
@needs(["test", "check"])
def default():
    pass


@task
def test():
    sh("env -u FORCE_COLOR poetry run tox")


@task
def check():
    sh("poetry run ruff check .")
    sh("poetry run ruff format --check .")
    sh("poetry run mypy")


@task
def format():
    sh("poetry run ruff check --fix .")
    sh("poetry run ruff format .")


@task
def coverage():
    sh("poetry run python bin/coverage")
