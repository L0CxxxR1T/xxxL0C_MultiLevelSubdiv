"""[xxxL0C] Multi-level Subdivision

面属性による可変細分化レベルと、境界の縫合・三角面化を行うアドオン。
RM_SubdivisionSurface のGeometry Nodesグループを各領域の細分化本体として流用する。
"""

bl_info = {
    "name": "[xxxL0C] Multi-level Subdivision",
    "author": "xxxL0C x Ranman",
    "version": (1, 0, 0),
    "blender": (4, 2, 0),
    "location": "Properties > Object, View3D > Sidebar > xxxL0C",
    "description": "Per-face subdivision levels with stitched boundaries",
    "category": "Mesh",
}

from . import translations
from . import properties
from . import display
from . import operators
from . import ui
from . import live_update
from . import level_overlay

_modules = (translations, properties, operators, ui, live_update, level_overlay)

def register():
    for module in _modules:
        module.register()

def unregister():
    for module in reversed(_modules):
        module.unregister()
