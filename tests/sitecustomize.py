# SPDX-License-Identifier: MIT
"""Python imports this at start-up when ``tests`` is on PYTHONPATH, so programs that a
test launches are redirected like the test process itself. Does nothing unless the test
runner set its variable."""
import isolation

isolation.redirect()
