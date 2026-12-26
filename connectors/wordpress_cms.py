"""WordPress CMS REST API connector (Full Build, Optional Write Path)."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from connectors.base import BaseConnector, ConnectorHealth, WriteResult
from core.config import get_settings

logger = logging.getLogger(__name__)


class WordPressCMSConnector(BaseConnector):
    """Reads and updates WordPress post/page titles and meta descriptions via Application Password."""

    connector_name = "wordpress_cms"
    is_mock = False

    def __init__(
        self,
        enabled: bool | None = None,
        base_url: str | None = None,
        username: str | None = None,
        app_password: str | None = None,
    ) -> None:
        settings = get_settings()
        self.enabled = enabled if enabled is not None else settings.wordpress_enabled
        self.base_url = (base_url if base_url is not None else settings.wordpress_base_url).rstrip("/")
        self.username = username if username is not None else settings.wordpress_username
        self.app_password = app_password if app_password is not None else settings.wordpress_app_password

    def is_configured(self) -> bool:
        return bool(
            self.enabled
            and self.base_url
            and self.username
            and self.app_password
            and "xxxx-" not in self.app_password
        )

    def health_check(self) -> ConnectorHealth:
        if not self.enabled:
            return ConnectorHealth(
                connector=self.connector_name,
                configured=False,
                mock=False,
                healthy=True,
                detail="WordPress write path disabled (approved on-page proposals marked apply manually)",
            )
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail="WordPress REST API configured" if configured else "WordPress credentials missing",
        )

    def _auth(self) -> tuple[str, str]:
        return (self.username, self.app_password)

    def find_content_by_url(self, page_url: str) -> dict[str, Any] | None:
        """Resolve a WordPress page or post by URL slug."""
        if not self.is_configured():
            return None

        parsed = urlparse(page_url)
        slug = parsed.path.strip("/").split("/")[-1] or ""
        with httpx.Client(timeout=20.0, auth=self._auth()) as client:
            for endpoint in ("pages", "posts"):
                params = {"slug": slug} if slug else {"per_page": 1}
                resp = client.get(f"{self.base_url}/wp-json/wp/v2/{endpoint}", params=params)
                if resp.status_code == 200:
                    items = resp.json()
                    if items:
                        item = items[0]
                        return {
                            "id": item["id"],
                            "endpoint": endpoint,
                            "link": item.get("link", page_url),
                            "title": item.get("title", {}).get("rendered", ""),
                            "meta": item.get("meta", {}),
                        }
        return None

    def fetch_data(self, *, page_url: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if not self.is_configured():
            return {"configured": False, "mock": False, "content": None}
        if page_url:
            return {"configured": True, "mock": False, "content": self.find_content_by_url(page_url)}
        return {"configured": True, "mock": False, "content": None}

    def execute_action(self, action_type: str, payload: dict[str, Any]) -> WriteResult:
        """Publish an approved title/meta update or /llms.txt file to WordPress."""
        if action_type == "llms_txt_publish":
            return self._execute_llms_txt_publish(payload)

        if action_type != "onpage_update":
            return super().execute_action(action_type, payload)

        if not self.is_configured():
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message="Approved — apply manually (WordPress CMS not configured).",
                data={"url": payload.get("url"), "recommended_title": payload.get("title_tag")},
            )

        page_url = payload.get("url", "")
        content_id = payload.get("wp_content_id")
        endpoint = payload.get("wp_endpoint", "pages")

        if not content_id and page_url:
            resolved = self.find_content_by_url(page_url)
            if resolved:
                content_id = resolved["id"]
                endpoint = resolved["endpoint"]

        if not content_id:
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message=f"Approved — apply manually (could not map '{page_url}' to a WordPress post/page ID).",
                data=payload,
            )

        update_body: dict[str, Any] = {}
        if payload.get("title_tag"):
            update_body["title"] = payload["title_tag"]
        if payload.get("meta_description"):
            update_body["meta"] = {
                "_yoast_wpseo_metadesc": payload["meta_description"],
                "rank_math_description": payload["meta_description"],
                "description": payload["meta_description"],
            }

        try:
            with httpx.Client(timeout=20.0, auth=self._auth()) as client:
                resp = client.post(
                    f"{self.base_url}/wp-json/wp/v2/{endpoint}/{content_id}",
                    json=update_body,
                )
                resp.raise_for_status()
                updated = resp.json()
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=False,
                external_id=str(content_id),
                message=f"Published on-page update to WordPress {endpoint}/{content_id}.",
                data={"id": content_id, "endpoint": endpoint, "link": updated.get("link", page_url)},
            )
        except Exception as exc:
            logger.error("WordPress publish failed: %s", exc)
            return WriteResult(
                success=False,
                connector=self.connector_name,
                action_type=action_type,
                mock=False,
                manual_required=True,
                message=f"WordPress API update failed ({exc}); apply manually.",
                data=payload,
            )

    def create_draft_page(self, *, title: str, content: str, excerpt: str = "",
                          transport: httpx.BaseTransport | None = None) -> WriteResult:
        """Create a page as a draft, so a person still presses Publish in WordPress."""
        try:
            with httpx.Client(timeout=20.0, auth=self._auth(), transport=transport) as client:
                resp = client.post(f"{self.base_url}/wp-json/wp/v2/pages",
                                   json={"title": title, "content": content, "excerpt": excerpt, "status": "draft"})
                resp.raise_for_status()
                page = resp.json()
            return WriteResult(
                success=True, connector=self.connector_name, action_type="content_page_draft", mock=False,
                external_id=str(page.get("id", "")),
                message="Saved in WordPress as a draft page. Review and publish it there.",
                data={"id": page.get("id"), "link": page.get("link", "")},
            )
        except Exception as exc:
            logger.error("WordPress draft page failed: %s", exc)
            return WriteResult(
                success=False, connector=self.connector_name, action_type="content_page_draft", mock=False,
                manual_required=True, message=f"WordPress did not accept the draft ({exc.__class__.__name__}). "
                                              "Download the page from Content instead.",
            )

    def _execute_llms_txt_publish(self, payload: dict[str, Any]) -> WriteResult:
        """Publish an approved /llms.txt file via WordPress REST plugin endpoint if available."""
        if not self.is_configured():
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type="llms_txt_publish",
                mock=False,
                manual_required=True,
                message="Approved — apply manually (WordPress CMS not configured).",
                data={"llms_txt_url": payload.get("llms_txt_url"), "llms_txt_content": payload.get("llms_txt_content")},
            )

        content = payload.get("llms_txt_content", "")
        try:
            with httpx.Client(timeout=20.0, auth=self._auth()) as client:
                resp = client.post(
                    f"{self.base_url}/wp-json/llms-txt/v1/content",
                    json={"content": content},
                )
                if resp.status_code in {404, 405}:
                    return WriteResult(
                        success=True,
                        connector=self.connector_name,
                        action_type="llms_txt_publish",
                        mock=False,
                        manual_required=True,
                        message="Approved — apply manually (WordPress /wp-json/llms-txt/v1/content endpoint not installed).",
                        data=payload,
                    )
                resp.raise_for_status()
                body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            return WriteResult(
                success=True,
                connector=self.connector_name,
                action_type="llms_txt_publish",
                mock=False,
                manual_required=False,
                external_id=str(body.get("id", "llms.txt")),
                message=f"Published /llms.txt to WordPress at {self.base_url}/llms.txt.",
                data=body or {"llms_txt_url": f"{self.base_url}/llms.txt"},
            )
        except Exception as exc:
            logger.error("WordPress /llms.txt publish failed: %s", exc)
            return WriteResult(
                success=False,
                connector=self.connector_name,
                action_type="llms_txt_publish",
                mock=False,
                manual_required=True,
                message=f"WordPress /llms.txt publish failed ({exc}); apply manually.",
                data=payload,
            )
