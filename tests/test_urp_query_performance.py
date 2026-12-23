import unittest
from types import SimpleNamespace
from unittest.mock import patch

from urp import course_selection, query


class QueryParsingTests(unittest.TestCase):
    def test_grade_summary_reuses_the_same_parsed_overview(self):
        source = object.__new__(query.URP_query)
        source._score_html = ('<a name="2026学年第一学期"></a><table id="user" class="displayTag">'
                              '<tr><td></td><td></td><td>课程甲</td><td></td><td>2</td>'
                              '<td></td><td></td><td>95</td></tr></table>')
        with patch.object(query, 'BeautifulSoup', wraps=query.BeautifulSoup) as parse:
            self.assertEqual(source.get_semesters(), ['2026学年第一学期'])
            self.assertEqual(
                source.score_by_semester('2026学年第一学期'),
                [{'课程名': '课程甲', '学分': '2', '成绩': '95', 'course_no': '', 'course_seq': ''}],
            )
            self.assertEqual(parse.call_count, 1)

        headered = object.__new__(query.URP_query)
        headered._score_html = (
            '<a name="2026学年第一学期"></a><table id="user" class="displayTag">'
            '<thead><tr><th>课程号</th><th>课序号</th><th>课程名</th><th>学分</th><th>成绩</th></tr></thead>'
            '<tbody><tr><td>00201</td><td>01</td><td>课程甲</td><td>2</td><td>95</td></tr></tbody></table>'
        )
        with patch.object(query, 'BeautifulSoup', wraps=query.BeautifulSoup) as parse:
            self.assertEqual(headered.get_semesters(), ['2026学年第一学期'])
            self.assertEqual(
                headered.score_by_semester('2026学年第一学期'),
                [{'课程名': '课程甲', '学分': '2', '成绩': '95', 'course_no': '00201', 'course_seq': '01'}],
            )
            self.assertEqual(parse.call_count, 1)

    def test_direct_course_list_is_only_parsed_once(self):
        html = ('<form name="xkActionForm"><table id="user"><thead>'
                '<tr><th>课程号</th><th>课程名称</th></tr></thead>'
                '<tbody><tr><td>CS01</td><td>课程甲</td></tr></tbody></table></form>')
        source = SimpleNamespace(url='https://urp.example/', account='test',
                                 _request=lambda *_args, **_kwargs: SimpleNamespace(text=html))
        sanitize = course_selection.sanitize_urp_table_html
        with patch.object(course_selection, 'sanitize_urp_table_html', wraps=sanitize) as parse:
            overview = course_selection.fetch_course_selection_overview(source)
        self.assertTrue(overview['available'])
        self.assertEqual(overview['courses'][0]['course_name'], '课程甲')
        parse.assert_called_once_with(html)
