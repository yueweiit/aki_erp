"""Isolate optional commands from the Bench Redis connection's retry policy."""

from copy import copy

from redis import ConnectionPool, Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from redis.sentinel import SentinelConnectionPool

IO_TIMEOUT = 0.1


def short_redis_connection(source):
	pool = source.connection_pool
	if not isinstance(pool, SentinelConnectionPool):
		return Redis.from_pool(ConnectionPool(**_options(pool, IO_TIMEOUT)))

	# Preserve endpoint selection, authentication and TLS settings while also
	# bounding the discovery connections. The shared pools are left alone.
	manager = copy(pool.sentinel_manager)
	timeout = IO_TIMEOUT / (len(manager.sentinels) + 1)
	manager.sentinels = [
		Redis.from_pool(ConnectionPool(**_options(node.connection_pool, timeout)))
		for node in manager.sentinels
	]
	options = _options(pool, timeout)
	options.pop("connection_pool", None)
	return Redis.from_pool(_ShortSentinelPool(
		pool.service_name, manager, is_master=pool.is_master, check_connection=pool.check_connection, **options,
	))


def _options(pool, timeout):
	return dict(pool.connection_kwargs, connection_class=pool.connection_class, max_connections=1,
		socket_timeout=timeout, socket_connect_timeout=timeout, health_check_interval=0,
		retry=Retry(NoBackoff(), 0))


class _ShortSentinelPool(SentinelConnectionPool):
	def disconnect(self, inuse_connections=True):
		try:
			super().disconnect(inuse_connections=inuse_connections)
		finally:
			if inuse_connections:
				for node in self.sentinel_manager.sentinels:
					node.close()
