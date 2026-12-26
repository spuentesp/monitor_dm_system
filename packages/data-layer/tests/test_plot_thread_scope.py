"""Plot threads are never listed without saying whose (DL-6, M-8)."""

from __future__ import annotations

from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from monitor_data.schemas.story_outlines import PlotThreadFilter
from monitor_data.tools.neo4j_tools import neo4j_list_plot_threads
from pydantic import ValidationError


def test_a_list_without_a_scope_is_refused() -> None:
    with pytest.raises(ValidationError, match="required to list plot threads"):
        PlotThreadFilter(status="active")


@patch("monitor_data.tools.neo4j_tools.stories.get_neo4j_client")
def test_a_universe_limits_the_count_and_the_list(mock_get_client: Mock) -> None:
    read = mock_get_client.return_value.execute_read
    read.side_effect = [[{"total": 0}], []]
    universe_id = uuid4()

    neo4j_list_plot_threads(PlotThreadFilter(universe_id=universe_id, unresolved=True))

    for call in read.call_args_list:
        assert "s.universe_id = $universe_id" in call.args[0]
        assert "'open', 'active', 'advanced'" in call.args[0]
        assert call.args[1]["universe_id"] == str(universe_id)
