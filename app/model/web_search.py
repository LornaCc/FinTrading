"""全网搜索适配器（预留接口，第一版不接入任何付费搜索服务）。

当前没有任何实现：研究范围仅限用户上传/导入的材料。
未来接入时实现 WebSearchProvider.search(query) 并在 tools 中注册；
在此之前不要向用户或模型声称具备联网搜索能力。
"""


class WebSearchNotAvailable(Exception):
    pass


class WebSearchProvider:
    """接口预留。"""

    name = "web_search_stub"

    def search(self, query: str, limit: int = 5) -> list[dict]:
        raise WebSearchNotAvailable(
            "全网搜索未接入：本版本只研究用户提供的材料，不做互联网搜索"
        )


def get_web_search_provider() -> WebSearchProvider | None:
    """始终返回 None：未接入时不注册该工具。"""
    return None
