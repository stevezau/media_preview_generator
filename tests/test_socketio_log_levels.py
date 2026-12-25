"""Which log levels a Logs page socket receives."""

import pytest

from media_preview_generator.web.app import socketio
from media_preview_generator.web.settings_manager import get_settings_manager

LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


@pytest.mark.parametrize(
    ("saved_level", "chosen", "received"),
    [
        pytest.param("WARNING", [], LEVELS[2:], id="saved level on connect"),
        pytest.param("INFO", ["WARNING"], LEVELS[2:], id="chosen level and above"),
        pytest.param("INFO", ["DEBUG", "ERROR"], LEVELS[3:], id="old level rooms are left"),
        pytest.param("ERROR", ["nonsense"], LEVELS[1:], id="unknown level means INFO"),
    ],
)
def test_a_logs_socket_receives_its_level_and_above(flask_app, client, saved_level, chosen, received):
    get_settings_manager().set("log_level", saved_level)
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    socket = socketio.test_client(flask_app, namespace="/logs", flask_test_client=client)
    for level in chosen:
        socket.emit("set_level", {"level": level}, namespace="/logs")

    # logging_config sends each line to the room named after its level.
    for level in LEVELS:
        socketio.emit("log_message", {"level": level}, namespace="/logs", to=level)

    got = [event["args"][0]["level"] for event in socket.get_received("/logs") if event["name"] == "log_message"]
    socket.disconnect("/logs")
    assert got == received
