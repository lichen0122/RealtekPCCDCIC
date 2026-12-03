import pytest

import rtnas


@pytest.fixture(autouse=True)
def _nas_tried_again():
    """rtnas remembers for the whole process that the NAS did not answer; start every test fresh."""
    rtnas.reset_nas_down()
    yield
    rtnas.reset_nas_down()
