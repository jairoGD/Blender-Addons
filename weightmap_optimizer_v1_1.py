bl_info = {
    "name": "Weightmap Optimizer",
    "author": "OpenAI",
    "version": (1, 1, 0),
    "blender": (4, 0, 0),
    "location": "3D View > Sidebar > Weight Tools",
    "description": "Optimize bone weights and remove orphan vertex groups",
    "category": "Rigging",
}

import math
from collections import defaultdict

import bpy
from bpy.props import BoolProperty, FloatProperty, IntProperty, PointerProperty
from bpy.types import Operator, Panel, PropertyGroup


def optimize_weights(weights, threshold, maximum, normalize=False):
    """Return positive surviving weights, and any weight lost to the 1.0 cap.

    weights: iterable of (group_index, weight) pairs, each in [0, 1].
    No new influences are introduced. Preserve ratios where possible.
    """
    positive = sorted(((g, w) for g, w in weights if w > 0.0),
                      key=lambda item: (-item[1], item[0]))
    if not positive:
        return {}, 0.0

    keep = [(g, w) for g, w in positive if w >= threshold][:maximum]
    if not keep:
        keep = positive[:1]  # Never unbind a previously weighted vertex.

    original_total = math.fsum(w for _, w in positive)
    target = 1.0 if normalize else min(original_total, float(len(keep)))
    lost = 0.0 if normalize else max(0.0, original_total - target)

    # Bounded proportional redistribution. Saturated groups stay at 1.0;
    # any remaining weight goes to the other surviving groups.
    remaining = list(keep)
    output = {}
    budget = target
    while remaining:
        total = math.fsum(w for _, w in remaining)
        scale = budget / total
        saturated = [(g, w) for g, w in remaining if w * scale > 1.0]
        if not saturated:
            output.update((g, min(1.0, max(0.0, w * scale)))
                          for g, w in remaining)
            break
        saturated_ids = {g for g, _ in saturated}
        output.update((g, 1.0) for g in saturated_ids)
        budget -= len(saturated_ids)
        remaining = [(g, w) for g, w in remaining if g not in saturated_ids]
    return output, lost


def deform_group_ids(obj):
    names = set()
    for mod in obj.modifiers:
        if mod.type == 'ARMATURE' and mod.object and mod.use_vertex_groups:
            names.update(b.name for b in mod.object.data.bones if b.use_deform)
    return {g.index for g in obj.vertex_groups if g.name in names}


class WMO_Settings(PropertyGroup):
    threshold: FloatProperty(
        name="Threshold", description="Remove weights strictly below this value",
        default=0.01, min=0.0, max=1.0, precision=4, step=1,
    )
    max_influences: IntProperty(
        name="Max Influences", description="Maximum positive bone weights per vertex",
        default=4, min=1, soft_max=8,
    )
    normalize: BoolProperty(
        name="Normalize to 1.0", default=False,
        description="Normalize every processed weighted vertex; otherwise preserve its original weight sum where possible",
    )
    all_groups: BoolProperty(
        name="All Vertex Groups", default=False,
        description="Process every vertex group, including non-bone masks; use only if intended",
    )


class WMO_OT_Optimize(Operator):
    bl_idname = "object.wmo_optimize_weights"
    bl_label = "Optimize Weightmaps"
    bl_description = "Remove weak weights and redistribute to surviving influences across the active mesh"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode in {
            'OBJECT', 'EDIT', 'WEIGHT_PAINT'
        }

    def execute(self, context):
        obj = context.active_object
        settings = context.scene.wmo_settings
        if obj.data.users > 1:
            self.report({'WARNING'}, "Mesh data is shared. Make it single-user first.")
            return {'CANCELLED'}
        if not obj.is_editable or not obj.data.is_editable:
            self.report({'WARNING'}, "Mesh is not editable.")
            return {'CANCELLED'}
        eligible = ({g.index for g in obj.vertex_groups} if settings.all_groups
                    else deform_group_ids(obj))
        if not eligible:
            self.report({'WARNING'}, "No matching deform groups. Check the Armature modifier or enable All Vertex Groups.")
            return {'CANCELLED'}
        locked = {g.index for g in obj.vertex_groups if g.lock_weight} & eligible
        original_mode = obj.mode
        changed = removed = skipped = capped = 0
        try:
            if original_mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            # Read original assignments before modifying any vertex groups.
            removals = defaultdict(list)
            writes = defaultdict(list)
            for vertex in obj.data.vertices:
                weights = [(e.group, e.weight) for e in vertex.groups
                           if e.group in eligible]
                if not weights:
                    continue
                # Do not silently break locked group weights or their ratios.
                if any(g in locked and w > 0.0 for g, w in weights):
                    skipped += 1
                    continue
                weights = [(g, w) for g, w in weights if g not in locked]
                new, lost = optimize_weights(weights, settings.threshold,
                                             settings.max_influences, settings.normalize)
                if lost > 1e-6:
                    capped += 1
                touched = False
                for g, old in weights:
                    if g not in new:
                        removals[g].append(vertex.index)
                        removed += 1
                        touched = True
                    elif abs(new[g] - old) > 1e-8:
                        writes[g].append((vertex.index, new[g]))
                        touched = True
                if touched:
                    changed += 1

            for g, indices in removals.items():
                obj.vertex_groups[g].remove(indices)
            for g, assignments in writes.items():
                group = obj.vertex_groups[g]
                # Batch identical weights (notably rigid 1.0 weights).
                batches = defaultdict(list)
                for index, weight in assignments:
                    batches[weight].append(index)
                for weight, indices in batches.items():
                    group.add(indices, weight, 'REPLACE')
            obj.data.update()
        finally:
            if obj.mode != original_mode:
                try:
                    bpy.ops.object.mode_set(mode=original_mode)
                except RuntimeError:
                    self.report({'WARNING'}, "Could not restore the original mode.")

        message = f"Optimized {changed} vertices | Removed {removed} assignments"
        if skipped:
            message += f" | Locked: {skipped} skipped"
        if capped:
            message += f" | Weight sum capped: {capped}"
        self.report({'WARNING'} if skipped or capped else {'INFO'}, message)
        return {'FINISHED'}


def linked_bone_names(obj):
    """All bone names in armatures referenced by the mesh, including non-deform bones."""
    rigs = [mod.object for mod in obj.modifiers
            if mod.type == 'ARMATURE' and mod.object
            and mod.object.type == 'ARMATURE']
    if obj.parent and obj.parent.type == 'ARMATURE':
        rigs.append(obj.parent)
    if not rigs:
        return None
    return {bone.name for rig in rigs for bone in rig.data.bones}


def orphan_group_names(obj, bone_names):
    """Return unmatched groups, keeping explicitly locked groups intact."""
    return [group.name for group in obj.vertex_groups
            if group.name not in bone_names and not group.lock_weight]


class WMO_OT_DeleteOrphans(Operator):
    bl_idname = "object.wmo_delete_orphan_groups"
    bl_label = "Delete Orphan Vertex Groups"
    bl_description = ("Delete unlocked vertex groups with no matching bone in linked armatures, "
                      "including groups with weights; non-bone masks may be deleted")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return WMO_OT_Optimize.poll(context)

    def invoke(self, context, event):
        obj = context.active_object
        bones = linked_bone_names(obj)
        if bones is None or not bones:
            self.report({'WARNING'}, "No linked armature with bones found; nothing deleted.")
            return {'CANCELLED'}
        names = orphan_group_names(obj, bones)
        if not names:
            self.report({'INFO'}, "No unlocked orphan vertex groups found.")
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=440)

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        bones = linked_bone_names(obj)
        names = orphan_group_names(obj, bones) if bones else []
        layout.label(text=f"Delete {len(names)} orphan vertex group(s)?", icon='ERROR')
        layout.label(text="Groups with no matching bone will be removed.")
        layout.label(text="Non-bone masks may also be removed.")
        layout.label(text="Locked groups are protected.")
        for name in names[:8]:
            layout.label(text=name, icon='GROUP_VERTEX')
        if len(names) > 8:
            layout.label(text=f"... and {len(names) - 8} more")

    def execute(self, context):
        obj = context.active_object
        if obj.data.users > 1:
            self.report({'WARNING'}, "Mesh data is shared. Make it single-user first.")
            return {'CANCELLED'}
        if not obj.is_editable or not obj.data.is_editable:
            self.report({'WARNING'}, "Mesh is not editable.")
            return {'CANCELLED'}
        bones = linked_bone_names(obj)
        if bones is None or not bones:
            self.report({'WARNING'}, "No linked armature with bones found; nothing deleted.")
            return {'CANCELLED'}
        names = orphan_group_names(obj, bones)
        locked = sum(g.name not in bones and g.lock_weight for g in obj.vertex_groups)
        if not names:
            self.report({'INFO'}, f"No unlocked orphan groups found | Locked: {locked}")
            return {'CANCELLED'}
        original_mode = obj.mode
        removed = 0
        try:
            if original_mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            # Resolve by name every time: group indices shift after each deletion.
            for name in names:
                group = obj.vertex_groups.get(name)
                if group is not None:
                    obj.vertex_groups.remove(group)
                    removed += 1
            obj.data.update()
        finally:
            if obj.mode != original_mode:
                try:
                    bpy.ops.object.mode_set(mode=original_mode)
                except RuntimeError:
                    self.report({'WARNING'}, "Could not restore the original mode.")
        self.report({'INFO'}, f"Deleted {removed} orphan groups | Locked: {locked} preserved")
        return {'FINISHED'}


class WMO_PT_Panel(Panel):
    bl_label = "Weightmap Optimizer"
    bl_idname = "WMO_PT_weightmap_optimizer"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Weight Tools'

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def draw(self, context):
        layout = self.layout
        settings = context.scene.wmo_settings
        layout.prop(settings, "threshold")
        layout.prop(settings, "max_influences")
        layout.prop(settings, "normalize")
        layout.prop(settings, "all_groups")
        layout.separator()
        layout.operator("object.wmo_optimize_weights", icon='MOD_VERTEX_WEIGHT')
        layout.label(text="Entire active mesh", icon='INFO')
        layout.label(text="Locked weights are protected")
        layout.separator()
        layout.operator("object.wmo_delete_orphan_groups", icon='TRASH')


classes = (WMO_Settings, WMO_OT_Optimize, WMO_OT_DeleteOrphans, WMO_PT_Panel)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.wmo_settings = PointerProperty(type=WMO_Settings)


def unregister():
    del bpy.types.Scene.wmo_settings
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
