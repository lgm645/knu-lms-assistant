"""Visibility of an entire embedded document, not just its local elements."""
from playwright.sync_api import Frame, Page


def scope_is_visible(scope: Page | Frame) -> bool:
    if isinstance(scope, Frame):
        ancestor = scope
        while ancestor.parent_frame is not None:
            embedding = ancestor.frame_element()
            try:
                if not embedding.is_visible():
                    return False
                if not embedding.evaluate('''element => {
                    if (element.closest('[hidden], [aria-hidden="true"]')) return false;
                    for (let node = element; node; node = node.parentElement) {
                        if (getComputedStyle(node).opacity === '0') return false;
                    }
                    return true;
                }'''):
                    return False
            finally:
                embedding.dispose()
            ancestor = ancestor.parent_frame
    return True
