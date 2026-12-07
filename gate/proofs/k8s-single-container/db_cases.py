"""Inputs for test-database-workloads.py: one render context per database backend."""

CONTEXT = {
    "homelabinfra_config": {"timezone": "UTC"},
    "homelabinfra_infra": {"kubernetes": {"ingress_vip": "192.0.2.10"}},
}
CASES = {
    "mariadb": {
        "instance": "mariadb-test",
        "_mariadb_innodb_buffer_pool_size_mib": 512,
        "_mariadb_config_checksum": "abc",
        "app_config": {"app": {"image": "mariadb:11.8", "port": 3307, "storage": 8},
                       "kubernetes": {"root_host": "10.42.%"}},
    },
    "mysql": {
        "instance": "mysql-test",
        "_mysql_innodb_buffer_pool_size_mib": 512,
        "_mysql_config_checksum": "abc",
        "app_config": {"app": {"image": "mysql:8.4", "port": 3307, "storage": 8},
                       "kubernetes": {"root_host": "10.42.%"}},
    },
    "postgresql": {
        "instance": "postgresql-test",
        "_postgresql_shared_buffers_mib": 256,
        "_postgresql_effective_cache_size_mib": 768,
        "_postgresql_work_mem_mib": 4,
        "_postgresql_config_checksum": "abc",
        "app_config": {"app": {"port": 5433, "storage": 8, "client_cidrs": ["10.0.0.0/8", "192.0.2.0/24"]},
                       "kubernetes": {"image": "pgvector/pgvector:pg16", "superuser_cidr": "10.42.0.0/16"}},
    },
}
