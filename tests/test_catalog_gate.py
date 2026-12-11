import unittest
from unittest.mock import patch

from shared import catalog_gate


class CatalogGate(unittest.TestCase):
    def gate(self):
        values={'API_INSTANCE_COUNT':2,'DSH_WORKER_COUNT':3,'CLUSTER_LIBRARY_SEARCH_RPS':20,
                'CLUSTER_LIBRARY_SEARCH_BURST':10,'CLUSTER_LIBRARY_SEARCH_CONCURRENCY':8}
        with patch.object(catalog_gate,'value',side_effect=values.__getitem__):return catalog_gate.Gate()

    def test_short_burst_is_allowed_but_average_rate_remains_bounded(self):
        gate=self.gate()
        with gate.acquire():pass
        with gate.acquire():pass
        with self.assertRaises(catalog_gate.Busy):
            with gate.acquire():pass
        gate.updated-=.25
        with gate.acquire():pass

    def test_concurrency_slot_remains_independent_from_burst(self):
        gate=self.gate()
        with gate.acquire():
            with self.assertRaisesRegex(catalog_gate.Busy,'正在处理'):
                with gate.acquire():pass


if __name__=='__main__':unittest.main()
