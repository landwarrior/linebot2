"""定期配信 (cron) の処理.

有効ユーザーごとに各ソースから記事を集め、LINE へプッシュし、
Webhook へは次の JSON を送る。

{
    'to': '<LINE user id>',
    'date': 'YYYY/MM/DD',
    'urls': ['https://...', ...]
}

JPCERT 系 (Feed.webhook=False) は LINE のみ配信し、Webhook の urls には含めない。
urls の重複は除去する。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from dataclasses import dataclass
from typing import TypedDict

import requests

from Actions import Actions
from decos import log
from message import create_content, create_header, create_message


@dataclass(frozen=True)
class Feed:
    """定期配信の1ソース定義."""

    label: str
    """LINE 上の見出し."""
    must: bool = False
    """True ならユーザー設定に関わらず配信する."""
    webhook: bool = True
    """False なら Webhook の urls に載せない."""


class Article(TypedDict):
    """記事1件 (Actions の戻り値と同じ形)."""

    title: str
    link: str


@dataclass(frozen=True)
class UserFeedSettings:
    """ユーザーごとの任意ソースの配信オンオフ."""

    aitRanking: bool = False
    aitNewAll: bool = False
    itmediaNews: bool = False
    smartJp: bool = False
    zdjapan: bool = False
    techTarget: bool = False

    def enabled(self, feed_id: str) -> bool:
        """指定ソースがユーザー設定でオンか. 未知の ID は False."""
        return bool(getattr(self, feed_id, False))


class WebhookPayload(TypedDict):
    """Webhook へ送る JSON の形."""

    to: str
    date: str
    urls: list[str]


# 定期配信で扱うソース定義 (キーは Actions のメソッド名と揃える)
FEEDS: dict[str, Feed] = {
    "aitNewAll": Feed(label="アットマークITの全フォーラムの新着記事"),
    "aitRanking": Feed(label="アットマークITの本日の総合ランキング"),
    "itmediaNews": Feed(label="ITmedia NEWS 最新記事一覧"),
    "smartJp": Feed(label="スマートジャパンの新着記事"),
    "techCrunchJapan": Feed(label="Tech Crunch Japanのニュース一覧"),
    "zdjapan": Feed(label="ZDNet Japan 最新情報 総合"),
    "techTarget": Feed(label="TechTarget Japanの最新記事一覧"),
    "jpcertAlert": Feed(label="脆弱性関連情報", must=True, webhook=False),
    "jpcertNotice": Feed(label="注意喚起", must=True, webhook=False),
    "weeklyReport": Feed(label="JPCERT Weekly Report", must=True, webhook=False),
}

LOGGER = logging.getLogger(name="Lambda")


def push(user_id: str, message: dict) -> None:
    """プッシュ通知する.

    Args:
        user_id (str): 送信先のユーザー ID.
        message (dict): 送信するメッセージ.
    """
    if not user_id:
        # 送信先がなければ何もしない
        return
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ['access_token']}",
    }
    url = "https://api.line.me/v2/bot/message/push"
    payload = {"to": user_id, "messages": [message]}
    LOGGER.info(f"[REQUEST] param: {json.dumps(payload, ensure_ascii=False)}")
    res = requests.post(url, json=payload, headers=headers)
    LOGGER.info(f"[RESPONSE] [STATUS]{res.status_code} [HEADER]{res.headers} [CONTENT]{res.content}")


def _should_deliver(settings: UserFeedSettings, feed: Feed, feed_id: str, articles: list[Article] | None) -> bool:
    """ユーザー設定または must、かつ記事があるとき True."""
    return (settings.enabled(feed_id) or feed.must) and bool(articles)


def build_urls_for_webhook(
    settings: UserFeedSettings,
    articles: list[Article] | None,
    feed_id: str,
) -> list[str]:
    """Webhook 用に、1ソース分の記事 URL を返す.

    配信しないソース、webhook=False、記事なしのときは空リスト。

    Args:
        settings: ユーザーの配信設定.
        articles: サイトから取得した記事.
        feed_id: FEEDS のキー.
    """
    feed = FEEDS[feed_id]
    if not feed.webhook:
        return []
    if not _should_deliver(settings, feed, feed_id, articles):
        return []
    assert articles is not None
    return [article["link"] for article in articles]


def notify_webhook(user_id: str, urls: list[str]) -> None:
    """特定ユーザー向けに WebhookPayload を POST する.

    URL の重複は除去する。空なら送らない。送信失敗しても LINE 配信は止めない。

    Args:
        user_id: 送信先の LINE ユーザー ID.
        urls: 記事 URL の配列 (重複可。送信前に除去する).
    """
    unique_urls = list(dict.fromkeys(urls))
    if not unique_urls:
        return
    url = os.environ["webhook_url"]
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ['webhook_token']}",
    }
    today = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=9)).strftime("%Y/%m/%d")
    payload: WebhookPayload = {"to": user_id, "date": today, "urls": unique_urls}
    LOGGER.info(f"[WEBHOOK] param: {json.dumps(payload, ensure_ascii=False)}")
    try:
        res = requests.post(url, json=payload, timeout=10, headers=headers)
        LOGGER.info(f"[WEBHOOK] [STATUS]{res.status_code} [CONTENT]{res.content}")
    except requests.RequestException:
        LOGGER.exception("[WEBHOOK] request failed")


def build_contents(
    settings: UserFeedSettings,
    articles: list[Article] | None,
    feed_id: str,
) -> list:
    """LINE Flex の body に載せる、1ソース分の要素を生成する.

    見出し (Feed.label) と各記事。配信しない場合は空リスト。

    Args:
        settings: ユーザーの配信設定.
        articles: サイトから取得した記事.
        feed_id: FEEDS のキー.

    Returns:
        body の contents に連結する要素の配列.
    """
    feed = FEEDS[feed_id]
    if not _should_deliver(settings, feed, feed_id, articles):
        return []
    assert articles is not None
    contents = [create_header(feed.label, None)]
    for article in articles:
        contents.append(create_content(article["title"], article["link"]))
    return contents


class CronAction:
    """CloudWatch Events から呼ばれる定期配信."""

    def __init__(self, dynamo):
        """初期化する.

        Args:
            dynamo: DynamoDB クライアント.
        """
        self.dynamo = dynamo

    @log(LOGGER)
    async def execute(self):
        """有効ユーザーへ LINE プッシュし、続けて Webhook へ urls を送る."""
        user_settings: dict[str, UserFeedSettings] = {}

        for item in self.dynamo.scan(TableName="users")["Items"]:
            # 配信を有効にしているユーザーの情報を取得
            if item["enabled"]["BOOL"]:
                user_settings[item["user_id"]["S"]] = UserFeedSettings(
                    aitRanking=item.get("ait_enabled", {}).get("BOOL", False),
                    aitNewAll=item.get("ait_new_all_enabled", {}).get("BOOL", False),
                    itmediaNews=item.get("itmedia_news_enabled", {}).get("BOOL", False),
                    smartJp=item.get("smart_jp_enabled", {}).get("BOOL", False),
                    zdjapan=item.get("zdjapan_enabled", {}).get("BOOL", False),
                    techTarget=item.get("techTarget", {}).get("BOOL", False),
                )
        aitRanking = await Actions.aitRanking()
        aitNewAll = await Actions.aitNewAll()
        itmediaNews = await Actions.itmediaNews()
        smartJp = await Actions.smartJp()
        zdjapan = await Actions.zdjapan()
        techTarget = await Actions.techTarget()
        jpcertAlert = await Actions.jpcertAlert()
        jpcertNotice = await Actions.jpcertNotice()
        weeklyReport = await Actions.weeklyReport()

        sources: list[tuple[str, list[Article] | None]] = [
            ("aitRanking", aitRanking),
            ("aitNewAll", aitNewAll),
            ("itmediaNews", itmediaNews),
            ("smartJp", smartJp),
            ("zdjapan", zdjapan),
            ("techTarget", techTarget),
            ("jpcertAlert", jpcertAlert),
            ("jpcertNotice", jpcertNotice),
            ("weeklyReport", weeklyReport),
        ]
        for user_id, settings in user_settings.items():
            # ユーザーごとにコンテンツを生成し、配信
            contents = []
            urls_for_webhook = []
            for feed_id, articles in sources:
                contents.extend(build_contents(settings, articles, feed_id))
                urls_for_webhook.extend(build_urls_for_webhook(settings, articles, feed_id))
            header = create_header("定期実行", None)
            if len(contents) > 0:
                push(user_id, create_message(header, contents, None))
                notify_webhook(user_id, urls_for_webhook)
