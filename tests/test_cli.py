from traceviewer.__main__ import build_parser, main


class FakeServer:
    def __init__(self):
        self.served_config = None

    def serve(self, config):
        self.served_config = config


def test_parser_accepts_serve_command():
    args = build_parser().parse_args(["serve"])
    assert args.command == "serve"


def test_parser_accepts_cleanup_command():
    args = build_parser().parse_args(["cleanup"])
    assert args.command == "cleanup"


def test_parser_requires_a_command():
    import pytest

    with pytest.raises(SystemExit):
        build_parser().parse_args([])


def test_serve_dispatches_to_server_with_loaded_config(monkeypatch):
    monkeypatch.setenv("UI_LISTEN_ADDR", "127.0.0.1:1234")
    server = FakeServer()
    exit_code = main(["serve"], server=server)
    assert exit_code == 0
    assert server.served_config.ui_port == 1234


def test_cleanup_runs_without_error():
    assert main(["cleanup"]) == 0
