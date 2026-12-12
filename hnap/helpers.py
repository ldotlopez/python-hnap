#
# Copyright (C) 2021 Luis López <luis@cuarentaydos.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 3
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301,
# USA.

import contextvars
import functools
import logging

_LOGGER = logging.getLogger(__name__)

# Set while an auth_required call is running, so nested decorated calls
# (e.g. Siren.is_playing -> Device.call) neither re-check auth nor retry.
_inside_auth_required: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hnap_inside_auth_required", default=False
)


def auth_required(fn):
    """Authenticate before the call; re-login and retry once if rejected.

    A rejected session (SessionRejectedError) means the device answered and
    refused the request, so it did not run: retrying after a new login is not
    a transport retry.
    """

    @functools.wraps(fn)
    async def _wrap(access, *args, **kwargs):
        if _inside_auth_required.get():
            return await fn(access, *args, **kwargs)

        from .soapclient import SessionRejectedError

        token = _inside_auth_required.set(True)
        try:
            if not await access.is_authenticated():
                await access.authenticate()
            try:
                return await fn(access, *args, **kwargs)
            except SessionRejectedError:
                _LOGGER.debug(
                    "%s: session rejected during %s; logging in again and "
                    "retrying once",
                    access.config.hostname,
                    fn.__name__,
                )
                # The client already invalidated itself; a non-forced login
                # lets concurrent callers share one re-login.
                await access.authenticate()
                return await fn(access, *args, **kwargs)
        finally:
            _inside_auth_required.reset(token)

    return _wrap
