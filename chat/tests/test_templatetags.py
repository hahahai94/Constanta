import json
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.template import Template, Context
from django.utils import timezone
from datetime import timedelta

User = get_user_model()


class UserStatusTagTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='taguser', password='123')

    def test_status_online_recent(self):
        self.user.last_seen = timezone.now()
        result = self._render_status(self.user)
        self.assertIn('online', result)
        self.assertIn('онлайн', result)

    def test_status_offline_never(self):
        self.user.last_seen = None
        result = self._render_status(self.user)
        self.assertIn('offline', result)
        self.assertIn('давно', result)

    def test_status_offline_long_ago(self):
        self.user.last_seen = timezone.now() - timedelta(hours=2)
        result = self._render_status(self.user)
        self.assertIn('offline', result)
        self.assertIn('2 часа', result)
        self.assertNotIn('назад', result)

    def test_status_counts_minutes_beyond_one_day(self):
        """П-63: `timedelta.seconds` не содержит дни."""
        self.user.last_seen = timezone.now() - timedelta(days=2)
        result = self._render_status(self.user)
        self.assertIn('2 дня', result)
        self.assertNotIn('2880', result)
        self.assertNotIn('назад', result)

    def test_status_none_user(self):
        result = self._render_status(None)
        self.assertEqual(result.strip(), '')

    def _render_status(self, user):
        t = Template('{% load status_tags %}{{ user|user_status }}')
        return t.render(Context({'user': user}))


class CustomFilterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='cfilter', password='123')

    def test_in_mentions_empty(self):
        t = Template('{% load custom_filters %}{{ uid|in_mentions:"" }}')
        result = t.render(Context({'uid': '1'}))
        self.assertEqual(result, 'False')

    def test_in_mentions_present(self):
        mentions = json.dumps([1, 2, 3])
        t = Template('{% load custom_filters %}{{ uid|in_mentions:mj }}')
        result = t.render(Context({'uid': '1', 'mj': mentions}))
        self.assertEqual(result, 'True')

    def test_in_mentions_absent(self):
        mentions = json.dumps([2, 3])
        t = Template('{% load custom_filters %}{{ uid|in_mentions:mj }}')
        result = t.render(Context({'uid': '1', 'mj': mentions}))
        self.assertEqual(result, 'False')

    def test_in_mentions_invalid_json(self):
        t = Template('{% load custom_filters %}{{ uid|in_mentions:"not json" }}')
        result = t.render(Context({'uid': '1'}))
        self.assertEqual(result, 'False')

    def test_mention_class_present(self):
        mentions = json.dumps([1])
        t = Template('{% load custom_filters %}{{ uid|mention_class:mj }}')
        result = t.render(Context({'uid': '1', 'mj': mentions}))
        self.assertEqual(result, 'mentioned')

    def test_mention_class_absent(self):
        mentions = json.dumps([2])
        t = Template('{% load custom_filters %}{{ uid|mention_class:mj }}')
        result = t.render(Context({'uid': '1', 'mj': mentions}))
        self.assertEqual(result, '')

    def test_mention_class_empty(self):
        t = Template('{% load custom_filters %}{{ uid|mention_class:"" }}')
        result = t.render(Context({'uid': '1'}))
        self.assertEqual(result, '')

    def test_mention_class_invalid_json(self):
        t = Template('{% load custom_filters %}{{ uid|mention_class:"bad" }}')
        result = t.render(Context({'uid': '1'}))
        self.assertEqual(result, '')

    def test_ru_plural_participants(self):
        forms = 'участник,участника,участников'
        t = Template(
            '{% load custom_filters %}'
            '{{ count|ru_plural:"' + forms + '" }}'
        )
        cases = {
            0: '0 участников',
            1: '1 участник',
            2: '2 участника',
            4: '4 участника',
            5: '5 участников',
            11: '11 участников',
            12: '12 участников',
            14: '14 участников',
            21: '21 участник',
            22: '22 участника',
            25: '25 участников',
            101: '101 участник',
            111: '111 участников',
        }
        for count, expected in cases.items():
            with self.subTest(count=count):
                result = t.render(Context({'count': count}))
                self.assertEqual(result, expected)

    def test_ru_plural_invalid_value_passthrough(self):
        t = Template(
            '{% load custom_filters %}'
            '{{ count|ru_plural:"участник,участника,участников" }}'
        )
        self.assertEqual(t.render(Context({'count': None})), 'None')


class RenderMentionsTests(TestCase):
    """П-16: разметка упоминаний собирается при отображении, а не при записи."""

    def _render(self, content):
        t = Template('{% load custom_filters %}{{ content|render_mentions }}')
        return t.render(Context({'content': content}))

    def test_mention_is_highlighted(self):
        result = self._render('привет @alice!')
        self.assertIn('<span class="mention">@alice</span>', result)

    def test_plain_text_untouched(self):
        self.assertEqual(self._render('просто текст'), 'просто текст')

    def test_html_in_content_is_escaped(self):
        result = self._render('<script>alert(1)</script> @bob')
        self.assertNotIn('<script>', result)
        self.assertIn('&lt;script&gt;', result)
        self.assertIn('<span class="mention">@bob</span>', result)

    def test_all_is_highlighted(self):
        self.assertIn('<span class="mention">@all</span>', self._render('@all внимание'))

    def test_none_content(self):
        self.assertEqual(self._render(None), '')
