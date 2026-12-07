"""Deprecated name of the boat adapter. Use ``harbor_boat:BoatEnvironment``.

``harbor-box`` 0.1.x called the Box API, which boat turned off. This module
keeps ``-e harbor_box_environment:BoxEnvironment`` working on the boat API.
"""

import os
import warnings

from harbor_boat.environment import API_KEY_ENV, BoatEnvironment

_MESSAGE = (
    "harbor_box_environment:BoxEnvironment is deprecated. "
    "Use harbor_boat:BoatEnvironment and BOAT_API_KEY."
)


class BoxEnvironment(BoatEnvironment):
    @classmethod
    def preflight(cls, kwargs=None) -> None:
        warnings.warn(_MESSAGE, FutureWarning, stacklevel=2)
        if os.environ.get("BOX_API_KEY") and not os.environ.get(API_KEY_ENV):
            os.environ[API_KEY_ENV] = os.environ["BOX_API_KEY"]
        super().preflight(kwargs)


__all__ = ["BoxEnvironment"]
