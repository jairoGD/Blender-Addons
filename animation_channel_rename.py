bl_info = {
    "name": "Animation Channel Rename",
    "author": "OpenAI",
    "version": (1, 0, 1),
    "blender": (3, 6, 0),
    "location": "Dope Sheet / Graph Editor > Sidebar > Channel Rename",
    "description": "Find and replace channel names in the active object's Action",
    "category": "Animation",
}

import re
from collections import Counter

import bpy
from bpy.props import StringProperty


# Match named RNA keys, including escaped quotes/backslashes.
# RNA identifiers such as location and rotation_quaternion are preserved.
NAMED_KEY = re.compile(r'\["((?:\\.|[^"\\])*)"\]')


def replace_path_names(path, find, replacement):
    def replace_key(match):
        old_name = bpy.utils.unescape_identifier(match.group(1))
        new_name = old_name.replace(find, replacement)
        if new_name == old_name:
            return match.group(0)
        return '["' + bpy.utils.escape_identifier(new_name) + '"]'

    return NAMED_KEY.sub(replace_key, path)


def action_containers(animation_data):
    """Find the current object's animation data, including legacy Actions."""
    action = animation_data.action
    slots = list(getattr(action, "slots", ()))
    slot = getattr(animation_data, "action_slot", None)

    # Some Blender builds expose the layered API even for legacy Actions.
    # Resolve the slot by its stored handle when the object pointer is absent.
    if slot is None and slots:
        handle = getattr(animation_data, "action_slot_handle", None)
        if handle is not None:
            slot = next((item for item in slots if item.handle == handle), None)
        if slot is None and len(slots) == 1:
            # A single slot is unambiguous; do not change its assignment.
            slot = slots[0]

    # Prefer the exact slot for modern Actions, never another object's slot.
    containers = []
    if slot is not None:
        for layer in getattr(action, "layers", ()):
            for strip in layer.strips:
                bag = None
                channelbag = getattr(strip, "channelbag", None)
                if channelbag is not None:
                    try:
                        bag = channelbag(slot, ensure=False)
                    except (TypeError, RuntimeError, AttributeError):
                        pass
                if bag is None:
                    # Also support versions exposing the collection directly.
                    bag = next(
                        (item for item in getattr(strip, "channelbags", ())
                         if item.slot_handle == slot.handle),
                        None,
                    )
                if bag is not None and (len(bag.fcurves) or len(bag.groups)):
                    containers.append(bag)
        if containers:
            return containers

    # Legacy Actions (including builds with an empty or experimental layered
    # API) and the compatibility view in 4.4/4.5. A compatibility view only
    # exposes the first slot, so NEVER use it for a multi-slot Action.
    if len(slots) <= 1:
        curves = getattr(action, "fcurves", None)
        groups = getattr(action, "groups", None)
        if curves is not None and groups is not None:
            if len(curves) or len(groups):
                return [action]

    return []


def get_animation_data(context):
    obj = context.active_object
    if obj is None:
        return None, None
    ad = obj.animation_data
    if ad is None or ad.action is None:
        return obj, None
    return obj, ad


def plan_rename(containers, find, replacement):
    """Validate all changes before modifying any animation data."""
    plan = []
    for container in containers:
        groups = list(container.groups)
        curves = list(container.fcurves)
        group_names = [
            (group, group.name, group.name.replace(find, replacement))
            for group in groups
        ]
        curve_paths = [
            (curve, curve.data_path,
             replace_path_names(curve.data_path, find, replacement))
            for curve in curves
        ]

        for _, old, new in group_names:
            if old != new and (not new or len(new.encode("utf-8")) > 63):
                raise ValueError("A resulting group name is empty or too long (63 bytes)")

        # Reject new collisions instead of silently merging or losing animation.
        old_group_counts = Counter(old for _, old, _ in group_names)
        new_group_counts = Counter(new for _, _, new in group_names)
        if any(count > 1 and count > old_group_counts[name]
               for name, count in new_group_counts.items()):
            raise ValueError("Replacement would create duplicate channel group names")

        old_curve_counts = Counter((old, curve.array_index)
                                   for curve, old, _ in curve_paths)
        new_curve_counts = Counter((new, curve.array_index)
                                   for curve, _, new in curve_paths)
        if any(count > 1 and count > old_curve_counts[key]
               for key, count in new_curve_counts.items()):
            raise ValueError("Replacement would target the same F-Curve twice")

        plan.append((
            [(group, old, new) for group, old, new in group_names if old != new],
            [(curve, old, new) for curve, old, new in curve_paths if old != new],
            set(old_group_counts) | set(new_group_counts),
        ))
    return plan


def rename_groups(group_changes, reserved):
    # Temporary names avoid Blender's automatic suffixes when a destination
    # name is temporarily occupied by another group which will also be renamed.
    for index, (group, _, _) in enumerate(group_changes):
        serial = index
        while True:
            temporary = f"__acr_tmp_{serial}__"
            serial += 1
            if temporary not in reserved:
                break
        reserved.add(temporary)
        group.name = temporary

    for group, _, new in group_changes:
        group.name = new


class ACR_OT_replace(bpy.types.Operator):
    bl_idname = "animation.acr_replace"
    bl_label = "Replace Channels"
    bl_description = "Replace matching names in the current Action's groups and F-Curve paths"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        _, ad = get_animation_data(context)
        return ad is not None

    def execute(self, context):
        obj, ad = get_animation_data(context)
        if ad is None:
            self.report({"WARNING"}, "Select an object with an active Action")
            return {"CANCELLED"}

        find = context.window_manager.acr_find
        replacement = context.window_manager.acr_replace
        if not find:
            self.report({"WARNING"}, "Find must not be empty")
            return {"CANCELLED"}
        if find == replacement:
            self.report({"INFO"}, "Find and Replace are identical")
            return {"CANCELLED"}
        action = ad.action
        if not getattr(action, "is_editable", action.library is None):
            self.report({"WARNING"}, "The active Action is not editable")
            return {"CANCELLED"}

        containers = action_containers(ad)
        if not containers:
            slots = len(getattr(action, "slots", ()))
            self.report({"WARNING"}, f"No channels found (Blender {bpy.app.version_string}, {slots} Action slots)")
            return {"CANCELLED"}

        try:
            plan = plan_rename(containers, find, replacement)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}

        group_count = sum(len(groups) for groups, _, _ in plan)
        curve_count = sum(len(curves) for _, curves, _ in plan)
        if group_count + curve_count == 0:
            self.report({"INFO"}, "No matching channel names")
            return {"CANCELLED"}

        unresolved = set()
        for group_changes, curve_changes, reserved in plan:
            rename_groups(group_changes, reserved)
            for curve, _, new_path in curve_changes:
                curve.data_path = new_path
                # Warn but allow intentional retargeting to a future bone name.
                try:
                    obj.path_resolve(new_path)
                except (ValueError, AttributeError, TypeError):
                    unresolved.add(new_path)
                else:
                    # A previously broken path may have disabled evaluation.
                    curve.is_valid = True

        action.update_tag()
        obj.update_tag()
        if context.screen:
            for area in context.screen.areas:
                if area.type in {"DOPESHEET_EDITOR", "GRAPH_EDITOR", "NLA_EDITOR", "VIEW_3D"}:
                    area.tag_redraw()

        message = f"Renamed {group_count} groups and {curve_count} F-Curves"
        if unresolved:
            message += f"; {len(unresolved)} target paths not found on object"
        self.report({"WARNING"} if unresolved else {"INFO"}, message)
        return {"FINISHED"}


class ACR_PT_base:
    bl_label = "Channel Rename"
    bl_region_type = "UI"
    bl_category = "Channel Rename"

    def draw(self, context):
        layout = self.layout
        obj, ad = get_animation_data(context)
        if obj is None:
            layout.label(text="No active object", icon="INFO")
        elif ad is None:
            layout.label(text="No active Action", icon="INFO")
        else:
            layout.label(text=obj.name, icon="OBJECT_DATA")
            layout.label(text=ad.action.name, icon="ACTION")
            containers = action_containers(ad)
            curve_count = sum(len(container.fcurves) for container in containers)
            layout.label(text=f"{curve_count} F-Curves detected")
            if ad.action.users - int(ad.action.use_fake_user) > 1:
                layout.label(text="Shared Action", icon="ERROR")

        col = layout.column(align=True)
        col.prop(context.window_manager, "acr_find", text="Find")
        col.prop(context.window_manager, "acr_replace", text="Replace")
        row = layout.row()
        row.enabled = ad is not None and bool(context.window_manager.acr_find)
        row.operator(ACR_OT_replace.bl_idname, icon="FILE_REFRESH")


class ACR_PT_dopesheet(ACR_PT_base, bpy.types.Panel):
    bl_idname = "ACR_PT_dopesheet"
    bl_space_type = "DOPESHEET_EDITOR"


class ACR_PT_graph(ACR_PT_base, bpy.types.Panel):
    bl_idname = "ACR_PT_graph"
    bl_space_type = "GRAPH_EDITOR"


CLASSES = (ACR_OT_replace, ACR_PT_dopesheet, ACR_PT_graph)


def register():
    bpy.types.WindowManager.acr_find = StringProperty(
        name="Find", description="Case-sensitive text to find in channel names",
        default="", options={"SKIP_SAVE"},
    )
    bpy.types.WindowManager.acr_replace = StringProperty(
        name="Replace", description="Replacement text (can be empty)",
        default="", options={"SKIP_SAVE"},
    )
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    del bpy.types.WindowManager.acr_find
    del bpy.types.WindowManager.acr_replace


if __name__ == "__main__":
    register()
