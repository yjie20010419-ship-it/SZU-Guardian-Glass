import socket
import unittest
from unittest.mock import patch

from szu_guardian.direct_network import (
    AdapterDnsConfig,
    DirectRoute,
    PREFERRED_CAMPUS_NETWORK,
    local_ipv4_candidates,
)


class DirectNetworkTests(unittest.TestCase):
    @patch("szu_guardian.direct_network.windows_adapter_dns_configs")
    def test_fake_ip_and_link_local_addresses_are_excluded(
        self,
        windows_adapter_dns_configs,
    ):
        windows_adapter_dns_configs.return_value = []
        campus_example = str(PREFERRED_CAMPUS_NETWORK[42])
        with patch.object(
            socket,
            "gethostbyname_ex",
            return_value=(
                "test-pc",
                [],
                ["198.18.0.1", "169.254.1.2", "10.42.0.11", campus_example],
            ),
        ):
            result = local_ipv4_candidates()

        self.assertEqual(result, [campus_example, "10.42.0.11"])

    def test_rewrite_url_uses_direct_dns_result_and_preserves_host(self):
        route = DirectRoute("10.42.0.11")
        route._cache["net.szu.edu.cn"] = ["10.42.1.7"]

        url, host = route.rewrite_url(
            "https://net.szu.edu.cn/cgi-bin/get_challenge?callback=_"
        )

        self.assertEqual(host, "net.szu.edu.cn")
        self.assertEqual(
            url,
            "https://10.42.1.7/cgi-bin/get_challenge?callback=_",
        )

    @patch("szu_guardian.direct_network.query_a_record")
    @patch("szu_guardian.direct_network.windows_adapter_dns_configs")
    def test_discover_prefers_dns_from_the_matching_adapter(
        self,
        adapter_configs,
        query_a_record,
    ):
        adapter_configs.return_value = [
            AdapterDnsConfig(
                source_ip="10.42.0.11",
                dns_servers=("10.42.0.53", "10.42.0.54"),
                if_index=37, gateway="10.42.0.1", hardware=True,
            )
        ]
        query_a_record.return_value = ["10.42.1.7"]

        route = DirectRoute.discover()

        self.assertEqual(route.source_ip, "10.42.0.11")
        self.assertEqual(
            route.dns_servers,
            ("10.42.0.53", "10.42.0.54"),
        )
        query_a_record.assert_called_once_with(
            "net.szu.edu.cn",
            "10.42.0.53",
            "10.42.0.11",
            if_index=37,
        )

    @patch("szu_guardian.direct_network.query_a_record")
    def test_cached_address_is_refreshed_after_expiry(self, query_a_record):
        route = DirectRoute("10.42.0.11", dns_servers=("10.42.0.53",))
        query_a_record.side_effect = [["10.42.1.7"], ["10.42.1.8"]]
        with patch("szu_guardian.direct_network.time.monotonic", return_value=0.0):
            self.assertEqual(route.resolve("net.szu.edu.cn"), ["10.42.1.7"])
        with patch("szu_guardian.direct_network.time.monotonic", return_value=60.0):
            self.assertEqual(route.resolve("net.szu.edu.cn"), ["10.42.1.7"])
        with patch("szu_guardian.direct_network.time.monotonic", return_value=700.0):
            self.assertEqual(route.resolve("net.szu.edu.cn"), ["10.42.1.8"])
        self.assertEqual(query_a_record.call_count, 2)

    @patch("szu_guardian.direct_network.query_a_record")
    def test_failed_refresh_keeps_last_known_address(self, query_a_record):
        route = DirectRoute("10.42.0.11", dns_servers=("10.42.0.53",))
        query_a_record.side_effect = [["10.42.1.7"], OSError("timeout")]
        with patch("szu_guardian.direct_network.time.monotonic", return_value=0.0):
            route.resolve("net.szu.edu.cn")
        with patch("szu_guardian.direct_network.time.monotonic", return_value=700.0):
            self.assertEqual(route.resolve("net.szu.edu.cn"), ["10.42.1.7"])

    @patch("szu_guardian.direct_network.windows_adapter_dns_configs")
    def test_local_candidates_exclude_fake_ip_adapter(self, adapter_configs):
        adapter_configs.return_value = [
            AdapterDnsConfig("10.42.0.11", ("10.42.0.53",)),
        ]

        self.assertEqual(local_ipv4_candidates(), ["10.42.0.11"])


if __name__ == "__main__":
    unittest.main()
