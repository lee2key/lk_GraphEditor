"""A single-channel F-Curve editor in a Blender area."""

import json

import blf
import bpy
from bl_ui import space_dopesheet
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, IntProperty, StringProperty

from . import canvas, curves, operators


_draw_handle = None
_layout_key = 'animation_graph_editor_layout'


def close_view(area, space):
    view = canvas.views.pop(space.as_pointer(), None)
    if view:
        if area.spaces.active == space and view.previous_type:
            area.ui_type = view.previous_type
        area.tag_redraw()


# Blender keeps references to dynamic enum strings while the popup is open.
_channel_items = {}


def channel_tokens(context):
    obj = context.active_object if context else None
    if not obj:
        return []
    return list(dict.fromkeys((*curves.channels(obj), *curves.transforms(obj))))


def channel_items(space, context):
    result = []
    for index, token in enumerate(channel_tokens(context)):
        if token not in _channel_items:
            _channel_items[token] = (json.dumps(token), curves.label(token))
        identifier, label = _channel_items[token]
        result.append((identifier, label, "", index))
    return result or [('EMPTY', 'Channels', '', 0)]


def channel_get(manager):
    space = bpy.context.space_data
    view = canvas.views.get(space.as_pointer()) if space else None
    tokens = channel_tokens(bpy.context)
    return tokens.index(view.token) if view and view.token in tokens else 0


def channel_set(manager, index):
    context = bpy.context
    space = context.space_data
    if not space:
        return
    view = canvas.views.get(space.as_pointer())
    tokens = channel_tokens(context)
    if view and 0 <= index < len(tokens):
        view.token = tokens[index]
        view.select(())
        view.fit(context, curves.channels(context.active_object).get(view.token))
        context.area.tag_redraw()


# Timeline shares its playback controls with other animation editors. Wrap only
# the Dope Sheet module's binding, and only decorate the Timeline layout.
class TimelineLayout:
    def __init__(self, layout, graph_context=None):
        self.layout = layout
        self.graph_context = graph_context
        self.before_controls = True

    def __getattr__(self, name):
        return getattr(self.layout, name)

    def popover(self, **kwargs):
        result = self.layout.popover(**kwargs)
        if self.graph_context and kwargs.get('panel') == 'TIME_PT_playback':
            channel_selector(self.layout, self.graph_context)
        return result

    def separator_spacer(self):
        self.layout.separator_spacer()
        if self.before_controls:
            self.before_controls = False
            self.layout.operator('age.open', text='', icon='FCURVE', depress=self.graph_context is not None)
        elif self.graph_context:
            tangent_buttons(self.layout, self.graph_context)


def timeline_playback(layout, context):
    if context.area.ui_type == 'TIMELINE':
        if context.space_data.as_pointer() in canvas.views:
            return graph_header(layout, context)
        layout = TimelineLayout(layout)
    return _native_playback(layout, context)


def legacy_timeline(context, layout):
    if context.space_data.as_pointer() in canvas.views and context.area.ui_type == "TIMELINE":
        return graph_header(layout, context)
    _legacy_header(context, TimelineLayout(layout))


def channel_selector(layout, context):
    view = canvas.views[context.space_data.as_pointer()]
    view.sync(context)
    label = curves.label(view.token) if view.token else 'Channels'
    channel = layout.row()
    blf.size(0, context.preferences.ui_styles[0].widget.points)
    text_width, _ = blf.dimensions(0, label)
    channel.ui_units_x = (text_width + 32) / 20
    channel.prop(context.window_manager, 'lk_graph_channel', text='')


def graph_header(layout, context):
    controls = TimelineLayout(layout, graph_context=context)
    if _native_playback:
        _native_playback(controls, context)
    else:
        # Older versions draw the Playback menu before calling the controls.
        channel_selector(layout, context)
        _legacy_header(context, controls)


def tangent_buttons(layout, context):
    view = canvas.views.get(context.space_data.as_pointer())
    if not view:
        return
    curve = view.sync(context)
    modes = layout.row(align=True)
    modes.ui_units_x = 4.0
    points = curve.keyframe_points if curve else []
    selected = operators.indices(points, view)
    modes.enabled = bool(selected and curves.editable(context.active_object, curve))
    active_modes = set()
    for i in selected:
        for side, neighbor in (('left', i - 1), ('right', i + 1)):
            if not 0 <= neighbor < len(points) or (view.sides and side not in view.sides):
                continue
            mode = (points[i-1] if side == 'left' else points[i]).interpolation
            if mode == 'BEZIER':
                key = points[i]
                kind = getattr(key, f'handle_{side}_type')
                handle = getattr(key, f'handle_{side}') - key.co
                direction = points[neighbor].co - key.co
                if kind == 'FREE' and abs(handle.y) <= 1e-6:
                    mode = 'FLAT'
                elif kind == 'VECTOR' or (
                    kind == 'FREE' and handle.dot(direction) > 0
                    and abs(handle.cross(direction)) <= 1e-5 * handle.length * direction.length
                ):
                    mode = 'LINEAR'
            active_modes.add(mode)
    for mode in operators.MODES:
        modes.operator('age.edit', text='', icon='REMOVE' if mode == 'FLAT' else 'IPO_' + mode, depress=active_modes == {mode}).action = mode


class AGE_OT_open(bpy.types.Operator):
    bl_idname = 'age.open'
    bl_label = 'lk_GraphEditor'
    bl_description = 'Open or close lk_GraphEditor in this area'

    @classmethod
    def poll(cls, context):
        return context.area and context.area.type not in {'TOPBAR', 'STATUSBAR'}

    def execute(self, context):
        area = context.area
        space = area.spaces.active
        if space.as_pointer() in canvas.views:
            close_view(area, space)
            return {'FINISHED'}
        previous = area.ui_type
        area.ui_type = 'TIMELINE'
        space = area.spaces.active
        view = canvas.View()
        view.previous_type = previous
        space_id = space.as_pointer()
        canvas.views[space_id] = view
        area.tag_redraw()
        return {'FINISHED'}


class AGE_OT_control(operators.ActiveGraph, bpy.types.Operator):
    bl_idname = 'age.control'
    bl_label = 'Animation Graph Navigation'
    bl_options = {'INTERNAL'}

    action: EnumProperty(items=[(v, v.title(), '') for v in
                                ('FIT', 'ALL', 'COPY', 'ZOOM_IN', 'ZOOM_OUT', 'START', 'PLAY', 'CLOSE')])

    def invoke(self, context, event):
        view = canvas.views[context.space_data.as_pointer()]
        curve = view.sync(context)
        points = curve.keyframe_points if curve else []
        if self.action == 'CLOSE':
            close_view(context.area, context.space_data)
        elif self.action == 'FIT':
            view.fit(context, curve, selection=True)
        elif self.action == 'ALL':
            view.select(k.co.x for k in points)
        elif self.action == 'COPY':
            copied = [curves.Key.read(k) for k in points if k.co.x in view.selected]
            if copied:
                operators.clipboard[:] = copied
        elif self.action == 'START':
            if context.screen.is_animation_playing:
                bpy.ops.screen.animation_cancel(restore_frame=False)
            scene = context.scene
            scene.frame_set(scene.frame_preview_start if scene.use_preview_range else scene.frame_start)
        elif self.action == 'PLAY':
            bpy.ops.screen.animation_play()
        else:
            pos = operators.mouse_in(context.region, event)
            frame = operators.plot_for(context, view).coord(pos).x
            a, b, low, high = view.bounds
            span = max(0.25, min(1000000, (b - a) * (0.85 if self.action == 'ZOOM_IN' else 1 / 0.85)))
            start = frame - (frame - a) * span / (b - a)
            view.bounds = start, start + span, low, high
            canvas.apply_time_range(context, view.bounds)
        context.area.tag_redraw()
        return {'FINISHED'}


classes = (operators.AGE_OT_edit, operators.AGE_OT_gesture,
           AGE_OT_open, AGE_OT_control)
_bindings = []


def register_keys():
    config = bpy.context.window_manager.keyconfigs.addon
    if not config:
        return
    km = config.keymaps.new(name='Dopesheet', space_type='DOPESHEET_EDITOR', region_type='WINDOW')

    def bind(op, key, value='PRESS', **modifiers):
        item = km.keymap_items.new('age.' + op, key, value, head=True, **modifiers)
        _bindings.append((km, item))
        return item.properties

    for key, action in (('ONE', 'BEZIER'), ('TWO', 'LINEAR'), ('THREE', 'CONSTANT'), ('FOUR', 'FLAT'),
                        ('DEL', 'DELETE'), ('X', 'DELETE'), ('V', 'PASTE')):
        bind('edit', key, ctrl=key == 'V').action = action
    for key, action in (('A', 'ALL'), ('C', 'COPY'), ('F', 'FIT'), ('SPACE', 'PLAY'), ('ESC', 'CLOSE')):
        bind('control', key, ctrl=key in {'A', 'C'}).action = action
    bind('control', 'A').action = 'ALL'
    bind('control', 'SPACE', shift=True).action = 'START'
    for key, mode in (('LEFTMOUSE', 'PICK'), ('R', 'ROTATE'), ('S', 'SCALE')):
        bind('gesture', key).mode = mode
    bind('gesture', 'LEFTMOUSE', shift=True).mode = 'PICK'
    bind('gesture', 'LEFTMOUSE', 'DOUBLE_CLICK').mode = 'PICK'
    # Blender handles region navigation before editor-specific keymaps.
    # The operator polls restrict these bindings to an open animation canvas.
    km = config.keymaps.new(name='View2D', space_type='EMPTY', region_type='WINDOW')
    bind('gesture', 'MIDDLEMOUSE').mode = 'PAN'
    bind('control', 'WHEELUPMOUSE').action = 'ZOOM_IN'
    bind('control', 'WHEELDOWNMOUSE').action = 'ZOOM_OUT'


@persistent
def redraw_views(*_):
    if canvas.views:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.spaces.active.as_pointer() in canvas.views:
                    area.tag_redraw()


@persistent
def save_layout(_):
    for screen in bpy.data.screens:
        if not screen.is_editable:
            continue
        layout = []
        for index, area in enumerate(screen.areas):
            view = canvas.views.get(area.spaces.active.as_pointer())
            if view:
                layout.append((index, view.previous_type, view.token))
        if layout:
            screen[_layout_key] = json.dumps(layout)
        elif _layout_key in screen:
            del screen[_layout_key]


@persistent
def load_layout(_):
    for screen in bpy.data.screens:
        if _layout_key not in screen:
            continue
        try:
            for index, previous, token in json.loads(screen[_layout_key]):
                if 0 <= index < len(screen.areas) and (screen.areas[index].type == 'INFO' or screen.areas[index].ui_type == 'TIMELINE'):
                    area = screen.areas[index]
                    area.ui_type = 'TIMELINE'
                    view = canvas.View()
                    view.previous_type = previous
                    view.initial_token = tuple(token) if token else None
                    canvas.views[area.spaces.active.as_pointer()] = view
                    area.tag_redraw()
        except (ValueError, TypeError):
            continue


@persistent
def reset_views(_):
    for screen in bpy.data.screens:
        for area in screen.areas:
            for space in list(area.spaces):
                if space.as_pointer() in canvas.views:
                    close_view(area, space)
    canvas.views.clear()
    operators.clipboard.clear()


def register():
    global _draw_handle
    for cls in classes:
        bpy.utils.register_class(cls)
    register_keys()
    _draw_handle = bpy.types.SpaceDopeSheetEditor.draw_handler_add(canvas.draw, (), 'WINDOW', 'POST_PIXEL')
    global _native_playback, _legacy_header
    _native_playback = getattr(space_dopesheet, 'playback_controls', None)
    if _native_playback:
        space_dopesheet.playback_controls = timeline_playback
    else:
        from bl_ui.space_time import TIME_HT_editor_buttons
        _legacy_header = TIME_HT_editor_buttons.draw_header
        TIME_HT_editor_buttons.draw_header = staticmethod(legacy_timeline)
    bpy.types.WindowManager.lk_graph_channel = EnumProperty(
        name="Channel", items=channel_items, get=channel_get, set=channel_set, options={'SKIP_SAVE'})
    bpy.app.handlers.load_pre.append(reset_views)
    bpy.app.handlers.load_post.append(load_layout)
    bpy.app.handlers.save_pre.append(save_layout)
    bpy.app.handlers.depsgraph_update_post.append(redraw_views)
    bpy.app.handlers.frame_change_post.append(redraw_views)


def unregister():
    for km, item in _bindings:
        km.keymap_items.remove(item)
    _bindings.clear()
    reset_views(None)
    save_layout(None)
    bpy.app.handlers.load_pre.remove(reset_views)
    bpy.app.handlers.load_post.remove(load_layout)
    bpy.app.handlers.save_pre.remove(save_layout)
    bpy.app.handlers.depsgraph_update_post.remove(redraw_views)
    bpy.app.handlers.frame_change_post.remove(redraw_views)
    if _native_playback:
        space_dopesheet.playback_controls = _native_playback
    else:
        from bl_ui.space_time import TIME_HT_editor_buttons
        TIME_HT_editor_buttons.draw_header = staticmethod(_legacy_header)
    del bpy.types.WindowManager.lk_graph_channel
    _channel_items.clear()
    bpy.types.SpaceDopeSheetEditor.draw_handler_remove(_draw_handle, 'WINDOW')
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
