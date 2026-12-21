import sys

import pytest

from trackio.cli import main


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("freeze", "Not supported. Static Spaces serve their data publicly"),
        ("sync", "Not supported with --sdk static."),
    ],
)
def test_private_help_says_static_spaces_cannot_be_private(
    command, expected, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", ["trackio", command, "--help"])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert expected in output
    assert "Make the new static Space private" not in output
