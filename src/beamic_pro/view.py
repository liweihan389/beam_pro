from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import replace

import numpy as np
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPen, QPixmap, QTransform, qRgb
from PySide6.QtWidgets import (QGraphicsEllipseItem, QGraphicsItem, QGraphicsLineItem,
                              QGraphicsRectItem, QGraphicsScene, QGraphicsTextItem, QGraphicsView)

from .display import display_indices, display_levels


class BeamView(QGraphicsView):
    roi_selected = Signal(object)
    frame_painted = Signal(int)
    reference_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.image_item = self.scene().addPixmap(QPixmap())
        self.image_item.setZValue(-10)
        self.setBackgroundBrush(QColor("#080f1c"))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(__import__("PySide6.QtGui", fromlist=["QPainter"]).QPainter.RenderHint.Antialiasing)
        self.setMinimumSize(480, 360)
        self.items = []
        self.reuse_overlay_items = True
        self._overlay_pool = {}
        self.selection = None
        self.selecting = False
        self.start_point = None
        self.rectangle = None
        self.dimensions = None
        self.displayed_frame_id = -1
        self.last_painted_id = -1
        self.auto_circle = True
        self.fixed_fit = None
        self.fixed_editable = False
        self.fixed_edited = False
        self.fixed_drag = None
        self.current_fit = None
        self.plugin_shapes = []
        self.track_center = True
        self.connect_centers = False
        self.fit_current = True
        self.fit_age_s = 0.0
        self.fit_failed = False
        self.preview_only = False
        self.render_times_ms = deque(maxlen=200)
        self.render_shape = None
        self.color_table = None
        self.color_threshold = None
        self.rendered_frame = None
        self.display_mode = "fixed"
        self.display_levels = None

    def set_display_mode(self, mode):
        if mode not in ("fixed", "auto"):
            raise ValueError("Unknown display mode")
        if mode != self.display_mode:
            self.display_mode = mode
            frame = self.rendered_frame
            self.rendered_frame = None
            self.display_levels = None
            if frame is not None:
                self.set_image(frame)

    def set_image(self, frame, fit=None):
        if self.rendered_frame is frame:
            return  # Fit overlays must not recolor the same numeric frame twice.
        started = time.perf_counter()
        self.preview_only = frame.full_scale is None
        h, w = frame.shape
        # Sample for the display only. Scene coordinates always remain original pixels.
        maximum = max(480, min(800, self.viewport().width()))
        stride = max(1, math.ceil(w / maximum))
        pixels = frame.pixels[::stride, ::stride]
        self.display_levels = display_levels(frame, pixels, self.display_mode)
        indices = display_indices(pixels, self.display_levels)
        # Palette positions describe display intensity, never a fitted boundary.
        threshold = .135
        if self.color_threshold != threshold:
            levels = [0., threshold * .3, threshold * .8, threshold,
                      threshold + .18 * (1 - threshold), threshold + .45 * (1 - threshold),
                      threshold + .75 * (1 - threshold), 1.]
            palette = np.array([[8, 10, 32], [55, 15, 95], [170, 30, 145], [25, 65, 215],
                                [20, 190, 220], [90, 210, 70], [255, 195, 25], [255, 255, 255]])
            colors = np.stack([np.interp(np.linspace(0, 1, 256), levels, palette[:, channel])
                               for channel in range(3)], axis=-1).astype(np.uint8)
            self.color_table = [qRgb(int(r),int(g),int(b)) for r,g,b in colors]
            self.color_threshold = threshold
        # Quantization is display-only; original pixels remain untouched for analysis.
        rh, rw = indices.shape
        self.render_shape = (rh, rw)
        image = QImage(indices.data, rw, rh, indices.strides[0], QImage.Format.Format_Indexed8).copy()
        image.setColorTable(self.color_table)
        self.image_item.setPixmap(QPixmap.fromImage(image))
        self.image_item.setTransform(QTransform.fromScale(stride, stride))
        self.displayed_frame_id = frame.frame_id
        self.rendered_frame = frame
        if self.dimensions != (w, h):
            self.dimensions = (w, h)
            self.setSceneRect(QRectF(0, 0, w, h))
            self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        self.render_times_ms.append((time.perf_counter() - started) * 1000)

    def clear_image(self):
        """A disconnected camera must not leave its raster presented as live."""
        self.selection = None
        self.selecting = False
        self.start_point = None
        if self.rectangle is not None:
            self.scene().removeItem(self.rectangle)
            self.rectangle = None
        self.clear_fixed_circle()
        self.overlays(None, [])
        self.image_item.setPixmap(QPixmap())
        self.rendered_frame = None
        self.display_levels = None
        self.dimensions = self.render_shape = None
        self.displayed_frame_id = self.last_painted_id = -1

    def set_fit_freshness(self, current, age_s, failed=False):
        self.fit_current = bool(current and age_s <= 2)
        self.fit_age_s = max(0., float(age_s))
        self.fit_failed = bool(failed)
        self.overlays(self.current_fit if age_s <= 2 else None, self.plugin_shapes)

    def overlays(self, fit=None, shapes=None):
        self.current_fit = fit
        self.plugin_shapes = shapes or []
        if not self.reuse_overlay_items:
            for pool in self._overlay_pool.values():
                for item in pool:
                    self.scene().removeItem(item)
            self._overlay_pool.clear()
        self.items.clear()
        used = {}

        def acquire(kind):
            pool = self._overlay_pool.setdefault(kind, [])
            index = used.get(kind, 0)
            if index == len(pool):
                item = kind()
                self.scene().addItem(item)
                pool.append(item)
            item = pool[index]
            used[kind] = index + 1
            item.setVisible(True)
            item.setPos(0, 0)
            item.setRotation(0)
            item.setData(0, None)
            item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations, False)
            return item

        def add_line(x1, y1, x2, y2, pen):
            item = acquire(QGraphicsLineItem)
            item.setLine(x1, y1, x2, y2)
            item.setPen(pen)
            return item

        def add_rect(x, y, width, height, pen, brush=None):
            item = acquire(QGraphicsRectItem)
            item.setRect(x, y, width, height)
            item.setPen(pen)
            item.setBrush(QBrush(brush) if brush is not None else QBrush(Qt.BrushStyle.NoBrush))
            return item

        def add_text(value):
            item = acquire(QGraphicsTextItem)
            if item.toPlainText() != value:
                item.setPlainText(value)
            return item

        def ellipse(x, y, rx, ry, angle, color, dashed=False):
            pen = QPen(QColor(color), 1.2)
            pen.setCosmetic(True)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
            item = acquire(QGraphicsEllipseItem)
            item.setRect(-rx, -ry, 2 * rx, 2 * ry)
            item.setPen(pen)
            item.setPos(x, y)
            item.setRotation(math.degrees(angle))
            self.items.append(item)
        def cross(x, y, color, role="", diagonal=False):
            pen = QPen(QColor(color), 1.5)
            pen.setCosmetic(True)
            outline = QPen(QColor("#101828"), 3.5)
            outline.setCosmetic(True)
            segments = [(x-4, y-4, x+4, y+4), (x-4, y+4, x+4, y-4)] if diagonal else [
                (x-5, y, x+5, y), (x, y-5, x, y+5)]
            for stroke in (outline, pen):
                for segment in segments:
                    item = add_line(*segment, stroke)
                    item.setData(0, role)
                    self.items.append(item)
        # Analysis and display have independent cadences. A fixed-reference
        # comparison may show the latest valid centre with its age explicitly
        # marked; this does not certify a same-frame or formal measurement.
        recent_reference = bool(self.fixed_fit is not None and not self.fit_failed and self.fit_age_s <= 2)
        live_valid = bool((self.fit_current or recent_reference) and fit and fit.valid
                          and fit.radius_minor > 0 and np.isfinite(fit.center).all())
        circle_fit = self.fixed_fit or fit
        if self.auto_circle and self.fixed_fit and self.connect_centers and live_valid:
            reference_x, reference_y = self.fixed_fit.boundary_center
            pen = QPen(QColor("#ffcc6e"), 1.4)
            pen.setCosmetic(True)
            if not self.fit_current:
                pen.setStyle(Qt.PenStyle.DashLine)
            item = add_line(reference_x, reference_y, fit.center_x, fit.center_y, pen)
            item.setData(0, "center_link")
            self.items.append(item)
        if self.auto_circle and circle_fit and circle_fit.radius_minor > 0:
            x, y = circle_fit.boundary_center
            ellipse(x, y, circle_fit.radius_major, circle_fit.radius_minor, circle_fit.angle_rad,
                    "#d5b4ff" if self.fixed_fit else ("#9aa9bd" if not self.fit_current else ("#f3ba62" if self.preview_only or not circle_fit.valid else "#7ce5cb")),
                    not circle_fit.valid or (not self.fixed_fit and (not self.fit_current or self.preview_only)))
            cross(x, y, "#d5b4ff" if self.fixed_fit else ("#7ce5cb" if circle_fit.valid else "#f3ba62"),
                  "circle_center")
            if not self.fixed_fit and not self.fit_current:
                text = add_text(("识别失败 · " if self.fit_failed else "") + f"上次定位，距收帧 {self.fit_age_s:.2f} 秒")
                text.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                text.setDefaultTextColor(QColor("#ffcc6e"))
                text.setPos(x + 8, y + 8)
                text.setData(0, "stale_fit")
                self.items.append(text)
            if self.fixed_fit:
                text = add_text("手动参考圈" if self.fixed_edited else "固定参考圈")
                text.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                text.setDefaultTextColor(QColor("#d5b4ff"))
                text.setPos(x + circle_fit.radius_major + 5, y)
                self.items.append(text)
                if self.fixed_editable:
                    handle = add_rect(-4, -4, 8, 8, QPen(QColor("#d5b4ff")), QColor("#d5b4ff"))
                    handle.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                    handle.setPos(x + circle_fit.radius_major * math.cos(circle_fit.angle_rad),
                                  y + circle_fit.radius_major * math.sin(circle_fit.angle_rad))
                    handle.setData(0, "reference_resize_handle")
                    self.items.append(handle)
        if live_valid and (self.fixed_fit is None or self.track_center):
            # With an unfixed circle, coincident centers need only one marker.
            if self.fixed_fit is not None or not self.auto_circle or np.linalg.norm(fit.center - fit.boundary_center) > .1:
                cross(fit.center_x, fit.center_y, "#f4fafc", "live_center", diagonal=True)
        if live_valid and self.fixed_fit and not self.fit_current and (self.track_center or self.connect_centers):
            text = add_text(f"最新定位 · 距收帧 {self.fit_age_s:.2f} s")
            text.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            text.setDefaultTextColor(QColor("#ffcc6e"))
            text.setPos(fit.center_x + 8, fit.center_y + 8)
            text.setData(0, "recent_center_age")
            self.items.append(text)
        for shape in shapes or []:
            try:
                if shape["kind"] == "horizontal_line":
                    y = float(shape["y"])
                    half = float(shape.get("half_height", 0))
                    if not math.isfinite(y) or not math.isfinite(half) or half < 0 or not self.dimensions:
                        continue
                    width, height = self.dimensions
                    if not 0 <= y < height:
                        continue
                    pen = QPen(QColor("#ffcc6e"), 1.5)
                    pen.setCosmetic(True)
                    item = add_line(0, y, width, y, pen)
                    item.setData(0, "height_target")
                    self.items.append(item)
                    brush = QColor("#ffcc6e")
                    brush.setAlpha(35)
                    band = add_rect(0, max(0,y-half), width, min(height,y+half)-max(0,y-half), QPen(Qt.PenStyle.NoPen), brush)
                    band.setData(0, "height_tolerance")
                    self.items.append(band)
                    label = add_text(str(shape.get("label", "等高目标")))
                    label.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                    label.setDefaultTextColor(QColor("#ffcc6e"))
                    label.setPos(4,y+3)
                    self.items.append(label)
                    continue
                if shape["kind"] in ("target", "circle", "ellipse"):
                    x, y = float(shape["x"]), float(shape["y"])
                    radius = max(0.3, float(shape.get("radius", 4)))
                    if not all(math.isfinite(v) for v in (x, y, radius)):
                        continue
                    ellipse(x, y, radius, max(0.3, float(shape.get("radius_y", radius))),
                            float(shape.get("angle_rad", 0)), "#ffcc6e")
                    cross(x, y, "#ffcc6e")
                    text = add_text(str(shape.get("label", "目标")))
                    text.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                    text.setDefaultTextColor(QColor("#ffcc6e"))
                    text.setPos(x + 6, y + 6)
                    self.items.append(text)
            except (KeyError, ValueError, TypeError):
                continue
        if self.selection:
            x0, y0, x1, y1 = self.selection
            pen = QPen(QColor("#8bb9ff"), 1, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            self.items.append(add_rect(x0, y0, x1-x0, y1-y0, pen))
        for kind, pool in self._overlay_pool.items():
            for item in pool[used.get(kind, 0):]:
                item.setVisible(False)

    def set_auto_circle(self, enabled):
        self.auto_circle = bool(enabled)
        if not enabled:
            self.fixed_fit = None
            self.fixed_editable = self.fixed_edited = False
            self.fixed_drag = None
            self.track_center, self.connect_centers = True, False
        self.overlays(self.current_fit, self.plugin_shapes)

    def toggle_fixed_circle(self):
        self.fixed_editable = self.fixed_edited = False
        self.fixed_drag = None
        if self.fixed_fit is not None:
            self.fixed_fit = None
        elif self.auto_circle and self.fit_age_s <= 2 and not self.fit_failed and self.current_fit and self.current_fit.valid:
            self.fixed_fit = self.current_fit
        self.track_center, self.connect_centers = True, False
        self.overlays(self.current_fit, self.plugin_shapes)

    def clear_fixed_circle(self):
        self.fixed_fit = None
        self.fixed_editable = self.fixed_edited = False
        self.fixed_drag = None
        self.track_center, self.connect_centers = True, False
        self.overlays(self.current_fit, self.plugin_shapes)

    def set_fixed_display(self, track_center, connect_centers):
        self.track_center = bool(track_center)
        self.connect_centers = bool(connect_centers)
        self.overlays(self.current_fit, self.plugin_shapes)

    def enable_selection(self, checked):
        self.selecting = checked
        if checked:
            self.set_fixed_editable(False)
        self.setDragMode(QGraphicsView.DragMode.NoDrag if checked else QGraphicsView.DragMode.ScrollHandDrag)

    def set_fixed_editable(self, enabled):
        self.fixed_editable = bool(enabled and self.fixed_fit is not None and self.auto_circle and not self.selecting)
        self.fixed_drag = None
        self.overlays(self.current_fit, self.plugin_shapes)
        self.reference_changed.emit()

    @staticmethod
    def reference_radius(fit, point):
        x, y = fit.boundary_center
        dx, dy = point.x() - x, point.y() - y
        c, s = math.cos(fit.angle_rad), math.sin(fit.angle_rad)
        return math.hypot((c * dx + s * dy) / fit.radius_major,
                          (-s * dx + c * dy) / fit.radius_minor)

    def edit_reference(self, fit, *, dx=0., dy=0., factor=1.):
        # A detached visual reference. Never mutate current_fit or measurements.
        factor = max(2. / fit.radius_minor, min(factor, 2 * max(self.sceneRect().width(), self.sceneRect().height(), 1) / fit.radius_major))
        self.fixed_fit = replace(fit, center_x=fit.center_x + dx, center_y=fit.center_y + dy,
            boundary_center_x=fit.boundary_center[0] + dx, boundary_center_y=fit.boundary_center[1] + dy,
            area_center_x=None if fit.area_center_x is None else fit.area_center_x + dx,
            area_center_y=None if fit.area_center_y is None else fit.area_center_y + dy,
            radius_major=fit.radius_major * factor, radius_minor=fit.radius_minor * factor)
        self.fixed_edited = True
        self.overlays(self.current_fit, self.plugin_shapes)
        self.reference_changed.emit()

    def mousePressEvent(self, event):
        if self.fixed_editable and self.fixed_fit and event.button() == Qt.MouseButton.LeftButton:
            point = self.mapToScene(event.position().toPoint())
            radius = self.reference_radius(self.fixed_fit, point)
            screen_radius = self.fixed_fit.radius_minor * self.transform().m11()
            edge = abs(radius - 1) * screen_radius <= min(10., .3 * screen_radius)
            if edge or radius < 1:
                self.fixed_drag = ("resize" if edge else "move", point, self.fixed_fit, max(radius, .01))
                event.accept()
                return
        if self.selecting and event.button() == Qt.MouseButton.LeftButton:
            self.start_point = self.mapToScene(event.position().toPoint())
            self.rectangle = self.scene().addRect(QRectF(self.start_point, self.start_point), QPen(QColor("#8bb9ff")))
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.fixed_drag is not None:
            mode, start, fit, radius = self.fixed_drag
            point = self.mapToScene(event.position().toPoint())
            if mode == "move":
                x, y = fit.boundary_center
                dx = min(self.sceneRect().right() - x, max(self.sceneRect().left() - x, point.x() - start.x()))
                dy = min(self.sceneRect().bottom() - y, max(self.sceneRect().top() - y, point.y() - start.y()))
                self.edit_reference(fit, dx=dx, dy=dy)
            else:
                self.edit_reference(fit, factor=self.reference_radius(fit, point) / radius)
            event.accept()
        elif self.start_point is not None:
            self.rectangle.setRect(QRectF(self.start_point, self.mapToScene(event.position().toPoint())).normalized())
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.fixed_drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            self.fixed_drag = None
            event.accept()
        elif self.start_point is not None:
            rect = self.rectangle.rect().intersected(self.sceneRect())
            self.scene().removeItem(self.rectangle)
            self.rectangle = None
            self.start_point = None
            if rect.width() >= 9 and rect.height() >= 9:
                self.selection = (int(rect.left()), int(rect.top()), int(rect.right()), int(rect.bottom()))
                self.roi_selected.emit(self.selection)
        else:
            super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        if self.fixed_editable and self.fixed_fit and not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120
            if steps:
                self.edit_reference(self.fixed_fit, factor=1.1 ** max(-10, min(10, steps)))
            event.accept()
            return
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        scale = self.transform().m11() * factor
        if 0.05 < scale < 100:
            self.scale(factor, factor)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if self.displayed_frame_id != self.last_painted_id and self.displayed_frame_id >= 0:
            self.last_painted_id = self.displayed_frame_id
            self.frame_painted.emit(self.displayed_frame_id)

