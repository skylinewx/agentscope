from pathlib import Path
import tempfile
from unittest import IsolatedAsyncioTestCase

from analysis_fixtures import OWNER, saved_fixture, rules
from analysis_extension.delivery import AnalysisDelivery
from analysis_extension.service import AnalysisService
from analysis_extension.store import AnalysisStore


def calendar_reply(requests):
    """Standalone monthly application fixture for the default Gregorian test data."""
    from analysis_extension.models import digest
    def bound(point, end, reference):
        year = point.get('year') or (int(reference[:4]) + point['yearOffset'])
        kind = point['type']
        width = {'YEAR': 12, 'HALF_YEAR': 6, 'QUARTER': 3, 'MONTH': 1}[kind]
        offset = (point.get('period', 1) - 1) * width
        return year * 12 + offset + (width - 1 if end else 0)
    items = []
    for request in requests:
        end = request.get('end') or request['start']
        start = request.get('start') or {**end, 'type': 'YEAR', 'period': 1}
        anchor = request.get('referencePeriod') or request.get('referenceDate')
        months = [f'{i//12:04d}Y{i%12+1:04d}' for i in range(bound(start, False, anchor), bound(end, True, anchor)+1)]
        items.append({'periodCodes': months, 'taskPeriodType': 'Y', 'ruleVersion': 'fixture-civil',
                      'resolutionId': digest(request)})
    return 'calendar-' + digest(requests), {'action':'resolvePeriods', 'status':'SUCCEEDED', 'periodResolutions': items}


class PresentationCase(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        from analysis_execution_fixtures import install_test_backend
        install_test_backend(self, self.root)
        self.store = AnalysisStore(self.root / "analysis-data")
        self.rules = rules()
        self.delivery = AnalysisDelivery(self.store, OWNER, self.root / "workspace", self.rules)
        async def authorize():
            pass
        self.service = AnalysisService(self.store, OWNER, authorize, self.rules, delivery=self.delivery)
        async def calendar(turn, requests):
            return calendar_reply(requests)
        self.service.calendar_reader = calendar

    async def publish(self, values=("100", "-1033.14", "-8300"), unit="元"):
        ref, selectors, scope = saved_fixture(self.store, values, unit=unit)
        result = await self.service.build([ref], selectors, scope, [
            {"id": "order", "operator": "SORT"}, {"id": "rank", "operator": "RANK"}, {"id": "count", "operator": "COUNT"},
            {"id": "sum", "operator": "SUM", "ruleRef": "fixture-additive"}], "build")
        self.ref = result["analysisRef"]
        views = [{"viewId": "view-" + v["derivedId"], "scopeId": result["scope"]["scopeId"],
                  "type": "BAR_RANK" if v["operator"] == "RANK" else "METRIC", "valueRefs": [v["derivedId"]]}
                 for v in result["derivedValues"] if v["operator"] in ("RANK", "COUNT", "SUM") and v["calculationValidation"] == "PASS"]
        expanded = []
        for view in views:
            if view['valueRefs'] == ['derived_count']:
                expanded.extend({**view, 'viewId': view['viewId'] + '-' + field, 'field': field}
                                for field in ('positive', 'negative', 'zero', 'unavailable'))
            else:
                expanded.append(view)
        views = expanded + [{'viewId':'display-order','scopeId':result['scope']['scopeId'],'type':'ORDER','valueRefs':['derived_order']}]
        artifact = self.store.get_analysis(OWNER, self.ref)
        views.append({'viewId': 'details', 'scopeId': result['scope']['scopeId'], 'type': 'TABLE', 'valueRefs': [f['factId'] for f in artifact['facts']]})
        views = [{**view, 'showUnit': True} for view in views]
        published = await self.service.publish(self.ref, [], views, "publish")
        self.path = published["delivery"]["path"]
        self.artifact = self.store.get_analysis(OWNER, self.ref)
        return published
