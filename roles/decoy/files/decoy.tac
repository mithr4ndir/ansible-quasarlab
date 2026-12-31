"""Start the enabled OpenCanary services and nothing else.

OpenCanary's own opencanary.tac imports every module it has, with their
dependencies. This one imports only what the decoy uses.

SECURITY: no Telnet. Twisted 26.4.0 lets a stranger fill the memory through it
(CVE-2026-115778), and there is no fixed release yet.
"""

import sys
from pathlib import Path

from twisted.application import service

from opencanary.config import config
from opencanary.logger import getLogger
from opencanary.modules.ftp import CanaryFTP
from opencanary.modules.http import CanaryHTTP

# twistd does not add the directory of this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from decoy_log import hide_passwords  # noqa: E402

logger = getLogger(config)
write = logger.log
logger.log = lambda data, retry=True: write(hide_passwords(data), retry)

application = service.Application("decoy")
# A service that cannot start raises here. Half a decoy must not look healthy.
for module in (CanaryFTP, CanaryHTTP):
    if config.moduleEnabled(module.NAME):
        started = module(config=config, logger=logger).getService()
        for item in started if isinstance(started, list) else [started]:
            item.setServiceParent(application)
