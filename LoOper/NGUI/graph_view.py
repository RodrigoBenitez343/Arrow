# NGUI/graph_view.py

import os
import sys
import logging
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtCore import QPoint, QRectF, Qt, pyqtSignal, QTimer
from PyQt5.QtGui import QCursor
from .constants import *
from .node_context_menu import NodeContextMenuManager
from .graph_elements import (
    UIComponents,
    GraphManager,
    NodeOperations,
    ViewManager,
    ConfigManager,
    ExportUtils,
    NodeTransforms
)
from .graph_elements.dnd_manager import DragDropManager
from .graph_elements.clipboard_manager import ClipboardManager
from .i18n import _
from player import workspace
# Branching is handled automatically during workflow execution

# Set up logger for this module
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# Where the canvas puts a just-built chain: a margin around its bounding box (a
# fraction of its size), the smallest viewport worth fitting into, and how long
# to wait for a canvas that has not been laid out yet.
_FOCUS_PADDING = 0.08
_FOCUS_MIN_VIEWPORT = 80
_FOCUS_RETRIES = 20
_FOCUS_RETRY_MS = 60

class GraphViewWidget(QWidget):
    """Widget for visualizing and managing sequence chains using NodeGraphQt"""
    
    # Emitted with the slug whenever the canvas switches workspace, so the
    # library and agent mode rescan instead of showing the old one's chains.
    workspace_changed = pyqtSignal(str)
    node_selected = pyqtSignal(int, int)
    sequence_selected = pyqtSignal(int)
    # Emitted with the selected Code node graph object when exactly one code
    # node is selected (Code Node Studio dock).
    code_node_selected = pyqtSignal(object)
    
    def __init__(self, parent=None, project_root=None):
        logger.info("Initializing GraphViewWidget")
        try:
            super().__init__(parent)
            # Initialize clipboard for copied nodes
            self.copied_nodes = []
            # Bumped whenever the canvas becomes a DIFFERENT chain (opened, or
            # cleared).  The Builder keys its chat session to this, so a new
            # chain never inherits the previous one's conversation.
            self._chain_epoch = 0
            # Last code-node id shown in the Code Node Studio (dedupe guard)
            self._last_code_selected_id = None
            # Initialize paste counter for positioning
            self._paste_counter = 0
            # Track last context menu scene position for paste anchoring
            self._last_context_scene_pos = None
            # Track the last scene position the mouse was over on the canvas:
            # paste anchors here, which stays correct when paste is triggered
            # from a toolbar button (the live cursor then sits on the button).
            self._last_canvas_scene_pos = None
            self.chain_config = {"sequences": [], "conditional_nodes": [], "llm_nodes": [], "chain_import_nodes": [], "form_filler_nodes": [], "code_nodes": [], "container_nodes": [], "context_nodes": [], "input_nodes": [], "handle_nodes": [], "mcp_nodes": [], "web_sequences": []}
            self.sequence_nodes = []
            self.action_nodes = []
            self.conditional_nodes = []
            self.llm_nodes = []
            self.form_filler_nodes = []
            self.code_nodes = []
            self.container_nodes = []
            self.context_nodes = []
            self.input_nodes = []
            self.current_view = 'sequence'  # Track current view: 'sequence' or 'action'
            self.current_sequence_idx = None  # Track currently selected sequence
            self.saved_sequence_state = None  # Store sequence view state when switching to action view
            
            # Initialize ready flag
            self._initialization_complete = False
            
            # Set up folder paths.  ``project_root`` is injectable so a test
            # (or a caller opening another tree) never migrates the real
            # chains folder of the running app.
            if project_root:
                project_root = os.path.abspath(project_root)
            elif getattr(sys, 'frozen', False):
                # In frozen builds, we want paths relative to the executable, 
                # not the temporary _MEIPASS directory.
                project_root = os.path.dirname(sys.executable)
            else:
                # In dev mode, use the repository root
                project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            
            self.sequences_folder = os.path.join(project_root, "sequences")
            self.chains_folder = os.path.join(project_root, "chains")
            self.web_sequences_folder = os.path.join(project_root, "web_sequences")
            
            # Ensure all folders exist
            os.makedirs(self.sequences_folder, exist_ok=True)
            os.makedirs(self.chains_folder, exist_ok=True)
            os.makedirs(self.web_sequences_folder, exist_ok=True)

            # Workspaces (player/workspace.py): one agent + its own chains
            # folder per workspace.  The legacy flat chains/ folder is migrated
            # into them once; from then on ``chains_folder`` is the ACTIVE
            # workspace's folder, which is what gates what the library lists
            # and what the agent may route to.
            self._legacy_chains_folder = self.chains_folder
            self.workspaces_root = workspace.root_for_chains(
                self._legacy_chains_folder)
            self._workspace_slug = ''
            try:
                report = workspace.migrate(self.workspaces_root,
                                           self._legacy_chains_folder)
                if report.get('moves'):
                    logger.info(
                        "Chains migrated into %d workspace(s): %d file(s), "
                        "%d import path(s) rewritten",
                        len(report.get('workspaces') or {}), report['moves'],
                        report.get('imports', 0))
            except Exception:
                # Never stop the editor from opening: an unmigrated tree keeps
                # the legacy folder and the user can move chains by hand.
                logger.exception('workspace migration failed; the legacy '
                                 'chains folder stays in use')
            try:
                self.set_workspace(
                    workspace.default_workspace(self.workspaces_root)['slug'],
                    remember=False)
            except Exception:
                logger.exception('no workspace could be opened; the library '
                                 'lists the legacy chains folder')
            
            logger.debug(f"Set sequences_folder to: {self.sequences_folder}")
            logger.debug(f"Set chains_folder to: {self.chains_folder}")
            logger.debug(f"Set web_sequences_folder to: {self.web_sequences_folder}")
            
            # Initialize modular components
            logger.debug("Initializing modular components...")
            self.ui_components = UIComponents(self)
            logger.debug("UIComponents initialized")
            self.graph_manager = GraphManager(self)
            logger.debug("GraphManager initialized")
            self.node_operations = NodeOperations(self)
            logger.debug("NodeOperations initialized")
            self.view_manager = ViewManager(self)
            logger.debug("ViewManager initialized")
            self.config_manager = ConfigManager(self)
            logger.debug("ConfigManager initialized")
            self.export_utils = ExportUtils(self)
            logger.debug("ExportUtils initialized")
            self.node_transforms = NodeTransforms(self)
            logger.debug("NodeTransforms initialized")
            self.context_menu_manager = NodeContextMenuManager(self)
            logger.debug("NodeContextMenuManager initialized")
            self.dnd_manager = DragDropManager(self)
            self.clipboard_manager = ClipboardManager(self)
            # Drag tracking for wrap-into-chain detection
            self._drag_start_pos = None
            self._drag_active = False
            
            # Branching is handled automatically during workflow execution
            
            logger.debug("Setting up UI...")
            self.setup_ui()
            logger.debug("Setting up node graph...")
            self.setup_node_graph()
            
            # Mark initialization as complete
            self._initialization_complete = True
            logger.info("GraphViewWidget initialization completed successfully")
        except Exception as e:
            logger.error(f"Error during GraphViewWidget initialization: {str(e)}", exc_info=True)
            raise
        
    def setup_ui(self):
        """Setup the UI for the node graph widget"""
        logger.debug("Setting up UI components")
        try:
            self.ui_components.setup_ui()
            logger.debug("UI setup completed successfully")
        except Exception as e:
            logger.error(f"Error setting up UI: {str(e)}", exc_info=True)
            raise

    def set_toolbar_visible(self, visible: bool):
        """Show or hide the right-side floating toolbar overlay."""
        try:
            toolbar = getattr(self, '_toolbar_widget', None)
            if toolbar is None:
                return
            toolbar.setVisible(bool(visible))
            self.ui_components.layout_floating_bars()
        except Exception as e:
            logger.error(f"Error toggling toolbar visibility: {e}")

    def setup_node_graph(self):
        """Setup the NodeGraphQt graph"""
        logger.debug("Setting up node graph")
        try:
            self.graph_manager.setup_node_graph()
            # Store reference to the node graph for easy access
            self.node_graph = self.graph_manager.node_graph
            self.graph = self.node_graph  # For backward compatibility
            # Enable hover tracking on the REAL graphics view so the last
            # canvas cursor position is recorded (paste anchors there) even
            # with no button pressed.
            try:
                _sv = self._scene_view()
                if _sv is not None:
                    _sv.setMouseTracking(True)
                    _vp = _sv.viewport() if hasattr(_sv, "viewport") else None
                    if _vp is not None:
                        _vp.setMouseTracking(True)
            except Exception as _e:
                logger.debug(f"Mouse-tracking enable skipped: {_e}")
            # Enable drag-and-drop of node types from the toolbar
            try:
                self._setup_drag_drop_dnd()
            except Exception as e:
                logger.warning(f"Drag-and-drop setup failed (non-critical): {e}")
            try:
                from .graph_elements.node_button_bar import NodeButtonBarManager
                self.node_button_manager = NodeButtonBarManager(self)
                self.node_button_manager.install()
            except Exception as e:
                logger.debug(f"Non-critical: node button manager init failed: {e}")
            # Floating delete drop zone (slides up from the bottom while dragging).
            try:
                from .widgets.delete_drop_zone import install_delete_drop_zone
                install_delete_drop_zone(self)
            except Exception as e:
                logger.debug(f"Non-critical: delete drop zone init failed: {e}")
            logger.debug("Node graph setup completed successfully")
        except Exception as e:
            logger.error(f"Error setting up node graph: {str(e)}", exc_info=True)
            raise

    def resizeEvent(self, event):
        """Handle resize events"""
        super().resizeEvent(event)
        try:
            self.ui_components.layout_floating_bars()
        except Exception:
            pass

    def showEvent(self, event):
        """Re-run the floating-bar layout once on screen. The first layout runs
        during construction with placeholder sizes, so the bars can settle wrong
        (e.g. the top bar spanning too wide) until a resize happens; this lays
        them out against the real, shown geometry."""
        super().showEvent(event)
        try:
            QTimer.singleShot(0, self.ui_components.layout_floating_bars)
        except Exception:
            pass

    def _scene_view(self):
        """Return the graph view object that can map cursor <-> scene.

        ``self.view`` is the NodeGraphWidget WRAPPER (a bare QWidget) with NO
        ``mapToScene``; every cursor->scene conversion must go through the real
        QGraphicsView, which NodeGraphQt exposes as ``node_graph.viewer()``
        (``NodeViewer``).  Silently using the wrapper made every paste land at
        the view centre ("random place").
        """
        try:
            ng = getattr(self.graph_manager, "node_graph", None)
            v = getattr(ng, "viewer", None)
            v = v() if callable(v) else v
            if v is not None and hasattr(v, "mapToScene"):
                return v
        except Exception:
            pass
        v = getattr(self, "view", None)
        if v is not None and hasattr(v, "mapToScene"):
            return v
        if v is not None and hasattr(v, "findChild"):
            try:
                from PyQt5.QtWidgets import QGraphicsView

                child = v.findChild(QGraphicsView)
                if child is not None:
                    return child
            except Exception:
                pass
        return None

    def keyPressEvent(self, event):
        """Handle keyboard events for copy/paste functionality"""
        from PyQt5.QtCore import Qt
        
        if event.key() == Qt.Key_C and event.modifiers() & Qt.ControlModifier:
            # Ctrl+C - Copy selected nodes
            self.copy_selected_nodes()
            event.accept()
        elif event.key() == Qt.Key_V and event.modifiers() & Qt.ControlModifier:
            # Ctrl+V - Paste copied nodes centered on the mouse cursor.
            paste_pos = None
            try:
                view = self._scene_view()
                if view is not None and hasattr(view, "mapFromGlobal"):
                    local_pos = view.mapFromGlobal(QCursor.pos())
                    scene_point = view.mapToScene(local_pos)
                    paste_pos = [int(scene_point.x()), int(scene_point.y())]
            except Exception:
                paste_pos = None
            self.paste_copied_nodes(paste_pos=paste_pos)
            event.accept()
        elif event.key() == Qt.Key_Delete:
            # Supr/Delete - Remove selected nodes. Ignore auto-repeat (holding
            # the key) so the delete runs ONCE, and route through the SAME
            # guarded entry point the trash drop zone uses.
            if not event.isAutoRepeat():
                self.request_delete_selected()
            event.accept()
        elif event.key() == Qt.Key_Z and event.modifiers() & Qt.ControlModifier:
            # Ctrl+Z - Undo last operation
            self.undo()
            event.accept()
        elif event.key() == Qt.Key_Y and event.modifiers() & Qt.ControlModifier:
            # Ctrl+Y - Redo last undone operation
            self.redo()
            event.accept()
        else:
            super().keyPressEvent(event)

    def undo(self):
        """Undo the last graph operation via NodeGraphQt's undo stack."""
        try:
            stack = self.node_graph.undo_stack()
            if stack and stack.canUndo():
                stack.undo()
        except Exception as e:
            logger.debug(f"Undo failed: {e}")

    def redo(self):
        """Redo the last undone graph operation via NodeGraphQt's undo stack."""
        try:
            stack = self.node_graph.undo_stack()
            if stack and stack.canRedo():
                stack.redo()
        except Exception as e:
            logger.debug(f"Redo failed: {e}")

    def focusInEvent(self, event):
        """Handle focus in events and delegate to the graph view if available"""
        try:
            # Delegate focus to the graph view if it exists and is ready
            if hasattr(self, 'view') and self.view is not None:
                self.view.setFocus()
            super().focusInEvent(event)
        except Exception as e:
            logger.debug(f"Focus event handling error (non-critical): {str(e)}")
            # Continue with default behavior even if delegation fails
            super().focusInEvent(event)

    def focusOutEvent(self, event):
        """Handle focus out events"""
        try:
            super().focusOutEvent(event)
        except Exception as e:
            logger.debug(f"Focus out event handling error (non-critical): {str(e)}")
            # Continue with default behavior
            super().focusOutEvent(event)

    def _setup_drag_drop_dnd(self):
        """Install drag-and-drop using the dedicated manager (backward compatible)."""
        try:
            self.dnd_manager.install()
            logger.debug("Drag-and-drop event filter installed via DragDropManager")
        except Exception as e:
            logger.error(f"Error installing drag-and-drop filter: {e}")

    def eventFilter(self, obj, event):
        """Handle drag enter and drop events on the graph widget."""
        try:
            from PyQt5.QtCore import QEvent
            from PyQt5.QtGui import QCursor
            handled = self.dnd_manager.handle_event(obj, event)
            if handled:
                return True
            elif event.type() == QEvent.MouseButtonPress:
                try:
                    self._drag_start_pos = event.globalPos()
                    self._drag_active = False
                except Exception:
                    pass
            elif event.type() == QEvent.MouseMove:
                try:
                    # Remember where the mouse is on the canvas so paste can
                    # anchor there even when invoked from a toolbar button.
                    _sp = None
                    if hasattr(event, "scenePos"):
                        _sp = event.scenePos()
                    elif hasattr(obj, "mapToScene") and hasattr(event, "pos"):
                        _sp = obj.mapToScene(event.pos())
                    if _sp is not None:
                        self._last_canvas_scene_pos = [int(_sp.x()), int(_sp.y())]
                except Exception:
                    pass
                try:
                    if self._drag_start_pos is not None:
                        delta = event.globalPos() - self._drag_start_pos
                        if delta.manhattanLength() >= 8:
                            self._drag_active = True
                except Exception:
                    pass
            elif event.type() == QEvent.MouseButtonRelease:
                try:
                    selected = self.node_graph.selected_nodes() if hasattr(self, 'node_graph') else []
                    for n in selected:
                        try:
                            x, y = n.pos()
                            sx, sy = self._snap_point(x, y)
                            if sx != x or sy != y:
                                n.set_pos(sx, sy)
                        except Exception:
                            pass
                    # Only check for wrap if the user was actually dragging (not just selecting)
                    if selected and self._drag_active:
                        self._check_wrap_into_chain(selected)
                    # Notify the Code Node Studio when exactly one Code node is selected
                    if not self._drag_active and len(selected) == 1:
                        try:
                            _n = selected[0]
                            if str(getattr(_n, '__identifier__', '') or '').lower() in (
                                'code', 'codencode', 'code.codencode',
                            ) or str(getattr(_n, '__identifier__', '') or '').lower().endswith('codencode'):
                                _nid = str(getattr(_n, 'id', '') or id(_n))
                                if _nid != getattr(self, '_last_code_selected_id', None):
                                    self._last_code_selected_id = _nid
                                    self.code_node_selected.emit(_n)
                        except Exception:
                            pass
                except Exception:
                    pass
                finally:
                    self._drag_start_pos = None
                    self._drag_active = False
        except Exception as e:
            logger.debug(f"Event filter non-critical error: {e}")
        return super().eventFilter(obj, event)
    
    def get_property_whitelist(self, node_type: str):
        return self.clipboard_manager.get_property_whitelist(node_type)

    def copy_selected_nodes(self):
        self.clipboard_manager.copy_selected_nodes()

    def paste_copied_nodes(self, paste_pos=None):
        return self.clipboard_manager.paste_copied_nodes(paste_pos)
    
    def show_custom_context_menu(self, pos):
        """Show the context menu for the graph"""
        logger.debug(f"Showing custom context menu at position: {pos}")
        try:
            # Check if view is properly initialized
            if not hasattr(self, 'view') or self.view is None:
                logger.warning("View not initialized yet, cannot show context menu")
                return
                
            # Get selected nodes
            selected_nodes = self.node_graph.selected_nodes()
            logger.debug(f"Selected nodes: {len(selected_nodes)}")
            # Get the first selected node if any
            node = selected_nodes[0] if selected_nodes else None
            if node:
                logger.debug(f"Context menu for node: {node.name()}")
            # ``pos`` arrives in the coordinates of the widget that carries the
            # CustomContextMenu policy (``node_graph.widget``), so it has to be
            # mapped to screen through THAT widget.  QCursor.pos() is not a
            # substitute: under Qt 5 high-DPI scaling it reports the wrong
            # global point on a non-primary monitor, which opened the menu on
            # the main screen while the window sat on another display.
            _sv = self._scene_view()
            src = getattr(getattr(self.graph_manager, "node_graph", None),
                          "widget", None)
            if src is None or not (src is self or self.isAncestorOf(src)):
                src = self
            global_pos = src.mapToGlobal(QPoint(pos))
            try:
                if _sv is not None:
                    self._last_context_scene_pos = _sv.mapToScene(
                        _sv.mapFromGlobal(global_pos))
            except Exception:
                self._last_context_scene_pos = None
            # Empty canvas: the radial node menu (the toolbar's special-node
            # cards fanned around the cursor) replaces the flat QMenu.  A
            # right-click on a NODE still gets its own menu, and Shift keeps
            # the old canvas menu, which still carries what the node bar does
            # not (Container, New Web Sequence record).
            if node is None and not (QApplication.keyboardModifiers() & Qt.ShiftModifier):
                self._show_radial_node_menu(global_pos)
                return
            self.context_menu_manager.show_context_menu(global_pos, node)
            logger.debug("Context menu displayed successfully")
        except Exception as e:
            logger.error(f"Error showing context menu: {str(e)}", exc_info=True)

    def _show_radial_node_menu(self, anchor=None):
        """Popup the radial node menu with the hub under *anchor* (global coords)."""
        from .widgets.radial_node_menu import RadialNodeMenu
        tip = anchor if anchor is not None else QCursor.pos()
        scene_pos = self._last_context_scene_pos
        self._radial_menu = RadialNodeMenu(self, scene_pos)
        self._radial_menu.show_at(tip)




    def _snap_point(self, x, y, grid=20):
        try:
            sx = int(round(x / float(grid)) * grid)
            sy = int(round(y / float(grid)) * grid)
            return [sx, sy]
        except Exception:
            return [x, y]

    def _check_wrap_into_chain(self, selected_nodes):
        """Check if any selected nodes overlap with an empty Chain Import node.
        If they do, trigger the 'wrap into chain' workflow."""
        try:
            from .nodes_resources.chain_import_node import ChainImportNode
            if not selected_nodes:
                return

            # Find all empty Chain Import nodes on the graph
            all_nodes = self.graph_manager.get_all_nodes()
            empty_chain_nodes = []
            for node in all_nodes:
                if not isinstance(node, ChainImportNode):
                    continue
                # An "empty" chain node has no chain_file configured
                chain_file = node.get_property('chain_file') or ''
                if not chain_file:
                    empty_chain_nodes.append(node)

            if not empty_chain_nodes:
                return

            # For each empty chain node, check if any selected node overlaps with it
            for chain_node in empty_chain_nodes:
                # Get chain node bounding rect
                chain_x, chain_y = chain_node.pos()
                chain_rect = getattr(chain_node, 'rect', None)
                if chain_rect:
                    chain_w = int(getattr(chain_rect, 'width', lambda: chain_rect.width())()) if callable(getattr(chain_rect, 'width', None)) else int(chain_rect.width())
                    chain_h = int(getattr(chain_rect, 'height', lambda: chain_rect.height())()) if callable(getattr(chain_rect, 'height', None)) else int(chain_rect.height())
                else:
                    chain_w, chain_h = 140, 60  # default node size

                # Expand the target area slightly for easier dropping
                margin = 30
                cx1 = chain_x - margin
                cy1 = chain_y - margin
                cx2 = chain_x + chain_w + margin
                cy2 = chain_y + chain_h + margin

                # Check if any selected node overlaps with this chain import node
                overlaps = False
                for sel_node in selected_nodes:
                    if sel_node is chain_node:
                        continue
                    if isinstance(sel_node, ChainImportNode):
                        continue  # nested chain imports not supported
                    sx, sy = sel_node.pos()
                    sel_rect = getattr(sel_node, 'rect', None)
                    if sel_rect:
                        sw = int(getattr(sel_rect, 'width', lambda: sel_rect.width())()) if callable(getattr(sel_rect, 'width', None)) else int(sel_rect.width())
                        sh = int(getattr(sel_rect, 'height', lambda: sel_rect.height())()) if callable(getattr(sel_rect, 'height', None)) else int(sel_rect.height())
                    else:
                        sw, sh = 140, 60

                    # Check rectangle overlap
                    if (sx < cx2 and sx + sw > cx1 and
                            sy < cy2 and sy + sh > cy1):
                        overlaps = True
                        break

                if overlaps:
                    logger.info(
                        f"Detected node overlap with empty Chain Import node {chain_node.id}, "
                        f"triggering wrap"
                    )
                    self.node_operations.wrap_selected_nodes_into_chain(
                        selected_nodes, chain_node
                    )
                    return

        except Exception as e:
            logger.debug(f"_check_wrap_into_chain error (non-critical): {e}")

    def add_conditional_node(self, position=None):
        """Add a new conditional node to the graph with comprehensive condition types"""
        logger.debug(f"Adding conditional node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_conditional_node(resolved_pos)
            logger.info(f"Conditional node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding conditional node: {str(e)}", exc_info=True)
            return None
    
    def add_web_sequence_node(self, position=None):
        """Add a previously recorded web session node to the graph"""
        logger.debug(f"Adding web sequence node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_web_sequence(resolved_pos)
            logger.info(f"Web sequence node added: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding web sequence node: {str(e)}", exc_info=True)
            return None

    def add_new_web_sequence(self, position=None):
        """Add a new web sequence node and record a session for it"""
        logger.debug(f"Adding new web sequence node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_new_web_sequence(resolved_pos)
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding new web sequence node: {str(e)}", exc_info=True)
            return None

    def add_blank_web_sequence(self, position=None):
        """Add an unassigned web sequence node (drag-and-drop from toolbar)"""
        logger.debug(f"Adding blank web sequence node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_blank_web_sequence(resolved_pos)
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding blank web sequence node: {str(e)}", exc_info=True)
            return None

    def edit_web_sequence(self, node):
        """Edit a web sequence node's properties via dialog"""
        try:
            self.node_operations.edit_web_sequence(node)
        except Exception as e:
            logger.error(f"Error editing web sequence node: {str(e)}", exc_info=True)

    def record_web_session(self, node):
        """Record a new web session and attach it to the node"""
        try:
            self.node_operations.record_web_session(node)
        except Exception as e:
            logger.error(f"Error recording web session: {str(e)}", exc_info=True)
    
    def add_llm_node(self, position=None):
        """Add a new LLM node to the graph"""
        logger.debug(f"Adding LLM node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_llm_node(resolved_pos)
            logger.info(f"LLM node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding LLM node: {str(e)}", exc_info=True)
            return None
    
    def add_form_filler_node(self, position=None):
        """Add a new Form Filling node to the graph"""
        logger.debug(f"Adding Form Filling node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_form_filler_node(resolved_pos)
            logger.info(f"Form Filling node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Form Filling node: {str(e)}", exc_info=True)
            return None

    def add_chain_import_node(self, position=None):
        """Add a new Chain Import node to the graph"""
        logger.debug(f"Adding Chain Import node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_chain_import_node(resolved_pos)
            logger.info(f"Chain Import node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Chain Import node: {str(e)}", exc_info=True)
            return None

    def add_code_node(self, position=None):
        """Add a new Code node to the graph"""
        logger.debug(f"Adding Code node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_code_node(resolved_pos)
            logger.info(f"Code node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Code node: {str(e)}", exc_info=True)
            return None

    def add_context_node(self, position=None):
        """Add a new Context node to the graph"""
        logger.debug(f"Adding Context node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_context_node(resolved_pos)
            logger.info(f"Context node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Context node: {str(e)}", exc_info=True)
            return None

    def edit_code_node(self, node):
        """Edit a Code node — opens the non-modal Code Node Studio dock."""
        logger.debug(f"Editing Code node: {node.name() if node else 'None'}")
        try:
            mw = self.window()
            if mw is not None and hasattr(mw, '_on_code_node_selected'):
                mw._on_code_node_selected(node)
                return
        except Exception:
            pass
        try:
            self.node_operations.edit_code_node(node)
        except Exception as e:
            logger.error(f"Error editing Code node: {str(e)}", exc_info=True)

    def edit_container_node(self, node):
        """Edit a Container node's properties"""
        logger.debug(f"Editing Container node: {node.name()}")
        try:
            self.node_operations.edit_container_node(node)
        except Exception as e:
            logger.error(f"Error editing Container node: {str(e)}", exc_info=True)

    def edit_context_node(self, node):
        """Edit a Context node's properties"""
        logger.debug(f"Editing Context node: {node.name()}")
        try:
            self.node_operations.edit_context_node(node)
        except Exception as e:
            logger.error(f"Error editing Context node: {str(e)}", exc_info=True)

    def add_input_node(self, position=None):
        """Add a new Input node to the graph"""
        logger.debug(f"Adding Input node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_input_node(resolved_pos)
            logger.info(f"Input node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Input node: {str(e)}", exc_info=True)
            return None

    def edit_input_node(self, node):
        """Edit an Input node's properties"""
        logger.debug(f"Editing Input node: {node.name()}")
        try:
            self.node_operations.edit_input_node(node)
        except Exception as e:
            logger.error(f"Error editing Input node: {str(e)}", exc_info=True)

    def add_handle_node(self, position=None):
        """Add a new Handle node to the graph"""
        logger.debug(f"Adding Handle node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_handle_node(resolved_pos)
            logger.info(f"Handle node added successfully: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Handle node: {str(e)}", exc_info=True)
            return None

    def edit_handle_node(self, node):
        """Edit a Handle node's properties"""
        logger.debug(f"Editing Handle node: {node.name()}")
        try:
            self.node_operations.edit_handle_node(node)
        except Exception as e:
            logger.error(f"Error editing Handle node: {str(e)}", exc_info=True)

    def add_mcp_node(self, position=None):
        """Add a new MCP Server node."""
        logger.debug(f"Adding MCP node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_mcp_node(resolved_pos)
            logger.info(f"MCP node added: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding MCP node: {str(e)}", exc_info=True)
            return None

    def edit_mcp_node(self, node):
        """Edit an MCP node's properties."""
        logger.debug(f"Editing MCP node: {node.name()}")
        try:
            self.node_operations.edit_mcp_node(node)
        except Exception as e:
            logger.error(f"Error editing MCP node: {str(e)}", exc_info=True)

    def add_output_node(self, position=None):
        """Add a new Output node."""
        logger.debug(f"Adding Output node at position: {position}")
        try:
            resolved_pos = self._resolve_creation_pos(position)
            result = self.node_operations.add_output_node(resolved_pos)
            logger.info(f"Output node added: {result.name() if result else 'None'}")
            try:
                if result and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(result)
            except Exception:
                pass
            return result
        except Exception as e:
            logger.error(f"Error adding Output node: {str(e)}", exc_info=True)
            return None

    def edit_output_node(self, node):
        """Edit an Output node's properties."""
        logger.debug(f"Editing Output node: {node.name()}")
        try:
            self.node_operations.edit_output_node(node)
        except Exception as e:
            logger.error(f"Error editing Output node: {str(e)}", exc_info=True)

    def _resolve_creation_pos(self, position):
        """Resolve a node creation position to scene coordinates list [x, y].

        Preference order:
        1) Provided position argument
        2) Last context menu scene position (right-click)
        3) View center mapped to scene
        4) Deterministic offset fallback
        """
        try:
            # 1) If a position is provided, normalize it
            if position is not None:
                try:
                    # QPointF-like object
                    return [int(position.x()), int(position.y())]
                except Exception:
                    pass
                if isinstance(position, (list, tuple)) and len(position) >= 2:
                    return [int(position[0]), int(position[1])]
                # Unknown type; fall through to other options

            # 2) Use last context menu scene position captured on right-click
            if getattr(self, "_last_context_scene_pos", None) is not None:
                sp = self._last_context_scene_pos
                return [int(sp.x()), int(sp.y())]

            # 3) Fallback to view center mapped to scene
            _sv = self._scene_view()
            if _sv is not None:
                sp = _sv.mapToScene(_sv.rect().center())
                return [int(sp.x()), int(sp.y())]

            # 4) Final fallback: deterministic offset so nodes don't overlap
            self._creation_counter = getattr(self, "_creation_counter", 0) + 1
            base_offset = 100
            return [100 + (self._creation_counter * base_offset), 100 + (self._creation_counter * base_offset)]
        except Exception:
            # Safe default
            return [100, 100]
    
    def add_sequence(self):
        """Add a new sequence node to the graph"""
        logger.debug("Adding sequence node")
        try:
            node = self.node_operations.add_sequence()
            try:
                if node and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.attach(node)
            except Exception:
                pass
            logger.info("Sequence node added successfully")
        except Exception as e:
            logger.error(f"Error adding sequence node: {str(e)}", exc_info=True)
    
    def add_action(self, sequence_node):
        """Add a new action to a sequence node"""
        logger.debug(f"Adding action to sequence node: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.add_action(sequence_node)
            logger.info("Action added successfully")
        except Exception as e:
            logger.error(f"Error adding action: {str(e)}", exc_info=True)

    def show_sequence_view(self):
        """Display the sequence nodes in the graph"""
        logger.debug("Switching to sequence view")
        try:
            self.view_manager.show_sequence_view()
            logger.info("Sequence view displayed successfully")
        except Exception as e:
            logger.error(f"Error showing sequence view: {str(e)}", exc_info=True)

    def show_action_view(self):
        """Display the action nodes of a selected sequence"""
        logger.debug("Switching to action view")
        try:
            self.view_manager.show_action_view()
            logger.info("Action view displayed successfully")
        except Exception as e:
            logger.error(f"Error showing action view: {str(e)}", exc_info=True)

    def auto_layout_nodes(self):
        """Automatically layout nodes in the graph for readability"""
        logger.debug("Auto-layout nodes")
        try:
            self.graph_manager.auto_layout_nodes()
            logger.info("Auto-layout completed successfully")
        except Exception as e:
            logger.error(f"Error during auto-layout: {str(e)}", exc_info=True)

    def clear_graph(self):
        """Clear all nodes and connections from the graph"""
        logger.debug("Clearing graph")
        try:
            # Builder annotations reference node ids that are about to die.
            self.flow_overlay().clear()
            # A new chain carries no description of its own.
            self.set_flow({})
            self._chain_epoch += 1
            self.graph_manager.clear_graph()
            logger.info("Graph cleared successfully")
        except Exception as e:
            logger.error(f"Error clearing graph: {str(e)}", exc_info=True)

    def flow_overlay(self):
        """The Builder's canvas annotations (section boxes + walk ring).

        Lazily created and owned by this widget: the panel asks for it on
        every turn, and a chain load / clear drops what it drew.
        """
        overlay = getattr(self, '_flow_overlay', None)
        if overlay is None:
            from .graph_elements.flow_overlay import FlowOverlay
            overlay = FlowOverlay(lambda: getattr(self, 'node_graph', None),
                                  parent=self)
            self._flow_overlay = overlay
        return overlay

    def _validate_conditional_nodes(self):
        """Validate conditional nodes in the graph"""
        logger.debug("Validating conditional nodes")
        try:
            self.export_utils.validate_conditional_nodes()
            logger.info("Conditional nodes validation completed successfully")
        except Exception as e:
            logger.error(f"Error validating conditional nodes: {str(e)}", exc_info=True)

    def get_chain_config(self):
        """Get the current chain configuration"""
        logger.debug("Getting chain configuration")
        try:
            config_copy = self.config_manager.get_chain_config()
            logger.debug(f"Chain config contains {len(config_copy.get('sequences', []))} sequences, {len(config_copy.get('conditional_nodes', []))} conditional nodes, {len(config_copy.get('llm_nodes', []))} LLM nodes, {len(config_copy.get('chain_import_nodes', []))} chain import nodes, {len(config_copy.get('form_filler_nodes', []))} form filler nodes, {len(config_copy.get('handle_nodes', []))} handle nodes, {len(config_copy.get('mcp_nodes', []))} mcp nodes, {len(config_copy.get('web_sequences', []))} web sequence nodes")
            return config_copy
        except Exception as e:
            logger.error(f"Error getting chain config: {e}")
            raise

    def save_current_state(self):
        """Save the current state of the node graph to the chain configuration"""
        logger.debug("Saving current state")
        try:
            self.config_manager.save_current_state()
            logger.info("Current state saved successfully")
        except Exception as e:
            logger.error(f"Error saving current state: {str(e)}", exc_info=True)
            raise

    def is_ready(self):
        """Check if the GraphViewWidget is fully initialized and ready for operations."""
        return (getattr(self, '_initialization_complete', False) and
                hasattr(self, 'node_graph') and self.node_graph is not None and
                hasattr(self, 'view') and self.view is not None)

    # -- workspaces (player/workspace.py) --------------------------------

    def workspaces(self):
        """Every workspace manifest on disk (sorted by name)."""
        return workspace.list_workspaces(self.workspaces_root)

    def workspace_slug(self):
        """The workspace the canvas is scoped to ('' before one is opened)."""
        return self._workspace_slug

    def active_workspace(self):
        """The active workspace manifest, or None when there is none."""
        slug = self._workspace_slug
        if not slug:
            return None
        return workspace.load(self.workspaces_root, slug)

    def set_workspace(self, slug, remember=True):
        """Scope the library and the agent to one workspace.

        The open chain is NOT closed: it is a canvas, not a workspace member,
        and closing it would throw away edits made after the last save.  What
        changes here is what the library lists and which chains the agent may
        route to — the workspace's own folder.
        """
        manifest = workspace.load(self.workspaces_root, slug)
        folder = workspace.chains_dir(self.workspaces_root, slug)
        os.makedirs(folder, exist_ok=True)
        self.chains_folder = folder
        self._workspace_slug = slug
        if remember:
            workspace.set_active_slug(self.workspaces_root, slug)
        logger.info("Workspace '%s' active: %s", manifest.get('name'), folder)
        try:
            self.workspace_changed.emit(slug)
        except Exception:
            logger.debug('workspace_changed had no listener', exc_info=True)
        return manifest

    # -- keeping the chain on screen ------------------------------------

    def focus_chain(self):
        """Frame the whole open chain in the canvas.

        Node positions come from the chain itself, so a chain recorded on
        another screen (or after a pan) can open entirely outside the visible
        area and the canvas looks empty.  Fitting the view to the chain's own
        bounding box is what "the chain is on screen" means here; a canvas that
        has not been laid out yet retries, because fitting a 0-size viewport
        computes a meaningless zoom.
        """
        self._focus_attempts = 0
        self._fit_chain_now()

    def _fit_chain_now(self):
        try:
            graph = getattr(self, 'node_graph', None)
            if graph is None:
                return
            viewer = graph.viewer()
            viewport = viewer.viewport()
            if (viewport.width() < _FOCUS_MIN_VIEWPORT or
                    viewport.height() < _FOCUS_MIN_VIEWPORT):
                attempts = getattr(self, '_focus_attempts', 0)
                if attempts < _FOCUS_RETRIES:
                    self._focus_attempts = attempts + 1
                    QTimer.singleShot(_FOCUS_RETRY_MS, self._fit_chain_now)
                else:
                    logger.debug(
                        "Chain focus skipped: the canvas never got a size")
                return
            views = [node.view for node in (graph.all_nodes() or [])
                     if getattr(node, 'view', None) is not None]
            if not views:
                self._focus_attempts = 0
                return
            bounds = QRectF()
            for view in views:
                bounds = bounds.united(view.sceneBoundingRect())
            if bounds.isNull() or bounds.isEmpty():
                return
            pad = max(bounds.width(), bounds.height()) * _FOCUS_PADDING
            bounds = bounds.adjusted(-pad, -pad, pad, pad)
            graph.clear_selection()
            viewer.set_scene_rect([bounds.x(), bounds.y(),
                                   bounds.width(), bounds.height()])
            # Never magnify past 100%: a two-node chain would otherwise be
            # drawn as two boxes filling the screen.
            if viewer.transform().m11() > 1.0:
                viewer.reset_zoom(bounds.center())
            self._focus_attempts = 0
            logger.info("Canvas focused on the chain: %d node(s), %.0fx%.0f",
                        len(views), bounds.width(), bounds.height())
        except Exception:
            logger.warning("The canvas could not be focused on the chain",
                           exc_info=True)

    def ensure_chain_visible(self):
        """Focus the chain only when the current view shows none of it.

        Used after a restored zoom/pan: the saved view is what the user left,
        so it is kept — unless it points at empty canvas, in which case the
        chain is brought back in front of them.
        """
        try:
            graph = getattr(self, 'node_graph', None)
            if graph is None:
                return
            viewer = graph.viewer()
            viewport = viewer.viewport()
            if (viewport.width() < _FOCUS_MIN_VIEWPORT or
                    viewport.height() < _FOCUS_MIN_VIEWPORT):
                return
            visible = viewer.mapToScene(viewport.rect()).boundingRect()
            nodes = [node for node in (graph.all_nodes() or [])
                     if getattr(node, 'view', None) is not None]
            if any(visible.intersects(node.view.sceneBoundingRect())
                   for node in nodes):
                return
            logger.info("No node of the chain is in view: focusing the chain")
            self.focus_chain()
        except Exception:
            logger.warning("Could not check that the chain is on screen",
                           exc_info=True)

    def load_chain(self, file_path):
        """Load a chain configuration from a file"""
        logger.debug(f"Loading chain from file: {file_path}")
        try:
            # Check if initialization is complete
            if not getattr(self, '_initialization_complete', False):
                logger.error("Cannot load chain: GraphViewWidget initialization not complete")
                raise RuntimeError("Graph view is not ready for chain loading")
            
            # Ensure the graph is properly initialized before loading
            if not hasattr(self, 'node_graph') or self.node_graph is None:
                logger.error("Node graph not initialized, cannot load chain")
                raise RuntimeError("Node graph not initialized")
                
            if not hasattr(self, 'view') or self.view is None:
                logger.error("Graph view not initialized, cannot load chain")
                raise RuntimeError("Graph view not initialized")
                
            self.config_manager.load_chain(file_path)
            # The loaded chain has its own nodes: previous annotations are stale.
            self.flow_overlay().clear()
            # A different chain is a different conversation for the Builder.
            self._chain_epoch += 1
            # A chain that describes itself shows that description unasked.
            self._show_stored_flow()
            # Its nodes sit where the file says; put them in front of the user.
            self.focus_chain()
            logger.info("Chain loaded successfully")
        except Exception as e:
            logger.error(f"Error loading chain: {str(e)}", exc_info=True)
            raise

    def _show_stored_flow(self):
        """Draw the chain's own box as soon as the canvas holds it.

        The metadata lives in the chain file, so the box is why it exists —
        requiring the user to ask the builder before seeing it is a bug.  A
        description that cannot be drawn (it names nodes an older build wrote)
        must not stop the chain from opening: it is logged, and the builder can
        re-describe the chain.
        """
        flow = self.get_flow()
        if not flow:
            return
        from player.builder import flow as bflow
        from player.builder import snapshot as bsnapshot
        try:
            snap = bsnapshot.build(self.graph_manager)
            # A ref this canvas does not have used to hide EVERY box: one stale
            # id raised and nothing was drawn.  The rest is still true, so it
            # is drawn and the stale refs are reported (the next save prunes
            # them out of the file for good).
            had_sections = bool(flow.get('sections'))
            flow, dropped = bflow.prune(snap, flow)
            if dropped:
                logger.warning(
                    'the chain\'s flow description names %d node(s) this '
                    'canvas does not have — drew the rest; save or re-describe '
                    'the chain to rewrite it', dropped)
            # A box frames its members: when the stored sections name no node
            # of this canvas, inventing phases instead drew frames around
            # whatever happened to sit in between.  Draw nothing and say so.
            boxes = ([] if had_sections and not flow.get('sections')
                     else bflow.sections(snap, flow))
            self.flow_overlay().show_sections(
                boxes, node_texts=bflow.node_texts(flow, snap))
            logger.info("Stored flow metadata drawn: %d section(s)", len(boxes))
        except Exception:
            logger.warning(
                'the chain carries a flow description that cannot be drawn on '
                'this canvas (stale node references) - ask the Builder to '
                'describe the chain again', exc_info=True)

    # -- the chain's own flow metadata (player/builder/flow.py) ---------

    def get_flow(self):
        """The chain's permanent description ({} when it has none)."""
        getter = getattr(self.config_manager, 'get_flow', None)
        return dict(getter() or {}) if callable(getter) else {}

    def set_flow(self, metadata):
        """Hold the description with the open chain; it is saved with it."""
        setter = getattr(self.config_manager, 'set_flow', None)
        if not callable(setter):
            raise RuntimeError(
                'this chain cannot carry flow metadata (no set_flow)')
        setter(dict(metadata or {}))

    def save_chain(self, file_path):
        """Save the current chain configuration to a file"""
        logger.debug(f"Saving chain to file: {file_path}")
        try:
            self.config_manager.save_chain(file_path)
            logger.info("Chain saved successfully")
        except Exception as e:
            logger.error(f"Error saving chain: {str(e)}", exc_info=True)
            raise

    def build_graph_from_config(self, config=None):
        """Build the graph from a chain configuration"""
        logger.debug("Building graph from config")
        try:
            # The boxes describe the chain that is about to be replaced.
            self.flow_overlay().clear()
            self.config_manager.build_graph_from_config(config)
            logger.info("Graph built successfully")
            # Programmatic builds (chain expansion, paste) show the boxes too.
            self._show_stored_flow()
            # ...and land on screen: a built chain is never left off-canvas.
            self.focus_chain()
            try:
                if hasattr(self, 'node_button_manager'):
                    self.node_button_manager.install()
            except Exception as e:
                logger.debug(f"Non-critical: failed to attach buttons after build: {e}")
        except Exception as e:
            logger.error(f"Error building graph from config: {str(e)}", exc_info=True)
            raise

    def export_as_executable(self):
        """Export the current chain as an executable batch file"""
        logger.debug("Exporting chain as executable")
        try:
            self.export_utils.export_as_executable()
            logger.info("Export completed successfully")
        except Exception as e:
            logger.error(f"Error exporting chain: {str(e)}", exc_info=True)
            raise

    def export_chain(self, bat_path, config):
        """Export the current chain configuration to a batch file"""
        logger.debug(f"Exporting chain to batch file: {bat_path}")
        try:
            self.export_utils.export_chain(bat_path, config)
            logger.info("Chain exported successfully")
        except Exception as e:
            logger.error(f"Error exporting chain: {str(e)}", exc_info=True)
            raise

    def edit_conditional(self, node):
        """Open the dialog to edit a conditional node"""
        logger.debug(f"Editing conditional node: {node.name() if node else 'None'}")
        try:
            self.node_operations.edit_conditional(node)
            logger.info("Conditional node edited successfully")
        except Exception as e:
            logger.error(f"Error editing conditional node: {str(e)}", exc_info=True)

    def edit_llm(self, node):
        """Open the dialog to edit an LLM node"""
        logger.debug(f"Editing LLM node: {node.name() if node else 'None'}")
        try:
            self.node_operations.edit_llm(node)
            logger.info("LLM node edited successfully")
        except Exception as e:
            logger.error(f"Error editing LLM node: {str(e)}", exc_info=True)

    def edit_llm_node(self, node):
        """Alias for edit_llm to support different call patterns"""
        self.edit_llm(node)

    def edit_chain_import_node(self, node):
        """Open the dialog to edit a Chain Import node"""
        logger.debug(f"Editing Chain Import node: {node.name() if node else 'None'}")
        try:
            self.node_operations.edit_chain_import_node(node)
            logger.info("Chain Import node edited successfully")
        except Exception as e:
            logger.error(f"Error editing Chain Import node: {str(e)}", exc_info=True)

    def edit_code_node(self, node):
        """Edit a Code node — opens the non-modal Code Node Studio dock."""
        logger.debug(f"Editing Code node: {node.name() if node else 'None'}")
        try:
            mw = self.window()
            if mw is not None and hasattr(mw, '_on_code_node_selected'):
                mw._on_code_node_selected(node)
                return
        except Exception:
            pass
        try:
            self.node_operations.edit_code_node(node)
        except Exception as e:
            logger.error(f"Error editing Code node: {str(e)}", exc_info=True)

    def edit_form_filler_node(self, node):
        """Open the dialog to edit a Form Filler node"""
        logger.debug(f"Editing Form Filler node: {node.name() if node else 'None'}")
        try:
            self.node_operations.edit_form_filler_node(node)
            logger.info("Form Filler node edited successfully")
        except Exception as e:
            logger.error(f"Error editing Form Filler node: {str(e)}", exc_info=True)

    def edit_sequence(self, node):
        """Open the dialog to edit a Sequence node"""
        logger.debug(f"Editing Sequence node: {node.name() if node else 'None'}")
        try:
            self.node_operations.edit_sequence(node)
            logger.info("Sequence node edited successfully")
        except Exception as e:
            logger.error(f"Error editing Sequence node: {str(e)}", exc_info=True)

    def expand_chain_import(self, node):
        """Expand a Chain Import node by opening it in a separate dialog for editing"""
        logger.debug(f"Opening chain editor for: {node.name() if node else 'None'}")
        try:
            from .dialogs.chain_expansion_dialog import ChainExpansionDialog
            dialog = ChainExpansionDialog(node, self)
            # An import without a valid chain file cannot be edited — the
            # dialog warned and left itself unbuilt; never show it (the old
            # flow exec_()'d an empty nested canvas and crashed natively).
            if not getattr(dialog, 'valid', True):
                dialog.deleteLater()
                logger.info("Chain editor skipped: no chain file configured")
                return
            dialog.exec_()
            # The dialog may have saved changes to the imported chain file
            # (added/renamed Output nodes or their variable names) — reload
            # the chain and reconcile the node's named data ports.
            try:
                cfg = node.get_chain_import_config()
                node.set_chain_import_data(
                    cfg.get('chain_file', ''),
                    cfg.get('import_mode', 'full'),
                    cfg.get('prefix', ''),
                    cfg.get('loop_count', 1),
                    cfg.get('extra_delay', 0),
                    cfg.get('enabled', True),
                )
            except Exception:
                pass
            logger.info("Chain editor dialog closed")
        except Exception as e:
            logger.error(f"Error opening chain editor: {str(e)}", exc_info=True)

    def expand_sequence(self, node):
        """Expand a Sequence node into an overlay showing its recorded steps.

        Like a chain import expansion, but the overlay shows the sequence's
        recorded actions as a graph and keeps only the top toolbar.
        """
        logger.debug(f"Opening sequence expansion for: {node.name() if node else 'None'}")
        try:
            from .dialogs.sequence_expansion_dialog import SequenceExpansionDialog
            dialog = SequenceExpansionDialog(node, self)
            dialog.exec_()
        except Exception as e:
            logger.error(f"Error opening sequence expansion: {str(e)}", exc_info=True)

    def expand_web_sequence(self, node):
        """Expand a Web Sequence node into an overlay of its recorded actions.

        The same editable overlay the desktop sequences use (the dialog infers
        the web kind from the node), so a browser session's individual actions
        can be inspected, reordered, removed and saved back to its file.
        """
        logger.debug(
            f"Opening web sequence expansion for: {node.name() if node else 'None'}")
        try:
            from .dialogs.sequence_expansion_dialog import SequenceExpansionDialog
            dialog = SequenceExpansionDialog(node, self, kind='web')
            dialog.exec_()
        except Exception as e:
            logger.error(
                f"Error opening web sequence expansion: {str(e)}", exc_info=True)

    def delete_node(self, node):
        """Delete a node from the graph"""
        logger.debug(f"Deleting node: {node.name() if node else 'None'}")
        try:
            try:
                if node and hasattr(self, 'node_button_manager'):
                    self.node_button_manager.detach(node)
            except Exception:
                pass
            self.node_operations.delete_node(node)
            logger.info("Node deleted successfully")
        except Exception as e:
            logger.error(f"Error deleting node: {str(e)}", exc_info=True)

    def delete_action_node(self, node):
        """Delete an action node from the graph"""
        logger.debug(f"Deleting action node: {node.name() if node else 'None'}")
        try:
            self.node_operations.delete_action_node(node)
            logger.info("Action node deleted successfully")
        except Exception as e:
            logger.error(f"Error deleting action node: {str(e)}", exc_info=True)

    def record_new_sequence(self):
        """Record a new sequence of actions.

        Returns True only when recording actually started (the user can still
        cancel the name prompt).
        """
        logger.debug("Recording new sequence")
        try:
            started = self.node_operations.record_new_sequence()
            logger.info("New sequence recorded successfully")
            return bool(started)
        except Exception as e:
            logger.error(f"Error recording new sequence: {str(e)}", exc_info=True)
            return False

    def record_sequence_at(self, position=None):
        """Record a desktop sequence that lands ON THE CANVAS at *position*.

        The node is inserted when the recording ends (ESC) — see
        ``finish_recorded_sequence``, called by the main window then — so the
        user gets the sequence where they asked for it instead of having to
        add it afterwards.
        """
        try:
            self._pending_sequence_insert_pos = self._resolve_creation_pos(position)
        except Exception:
            self._pending_sequence_insert_pos = None
        if not self.record_new_sequence():
            # Cancelled at the name prompt: nothing was recorded to insert.
            self._pending_sequence_insert_pos = None
            return False
        return True

    def cancel_pending_sequence_insert(self):
        """Drop a pending 'place the recorded sequence here' request (a
        recording that failed must not land on a later one)."""
        self._pending_sequence_insert_pos = None

    def finish_recorded_sequence(self, sequence_name=None):
        """Insert the sequence file that was JUST recorded at the pending spot.

        A recording started anywhere else has no pending spot and inserts
        nothing, so the toolbar's Record button keeps its old behaviour.
        """
        pos = getattr(self, '_pending_sequence_insert_pos', None)
        self._pending_sequence_insert_pos = None
        if pos is None:
            return None
        path = ''
        try:
            if sequence_name:
                candidate = os.path.join(self.sequences_folder,
                                         f"{sequence_name}.json")
                if os.path.exists(candidate):
                    path = candidate
            if not path:
                files = [os.path.join(self.sequences_folder, f)
                         for f in os.listdir(self.sequences_folder)
                         if f.endswith('.json')]
                path = max(files, key=os.path.getmtime) if files else ''
        except Exception as e:
            logger.error(f"Could not resolve the recorded sequence file: {e}")
        if not path:
            logger.warning("Recording finished but no sequence file was found")
            return None
        node = self.node_operations.add_sequence_from_file(path, pos)
        logger.info(f"Inserted recorded sequence {os.path.basename(path)} at {pos}")
        return node

    

    def refresh_sequences_toolbar(self):
        """Refresh sequences in the left sidebar."""
        try:
            chains_lib = getattr(self, 'chains_library', None)
            if chains_lib and hasattr(chains_lib, 'refresh_sequences_list'):
                chains_lib.refresh_sequences_list()
        except Exception as e:
            logger.error(f"Failed to refresh sequences list: {e}")

    def record_single_action(self, sequence_node):
        """Record a single action within a sequence"""
        logger.debug(f"Recording single action for sequence node: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.record_single_action(sequence_node)
            logger.info("Single action recorded successfully")
        except Exception as e:
            logger.error(f"Error recording single action: {str(e)}", exc_info=True)

    def remove_action_from_sequence(self, sequence_node):
        """Remove an action from a sequence"""
        logger.debug(f"Removing action from sequence node: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.remove_action_from_sequence(sequence_node)
            logger.info("Action removed successfully")
        except Exception as e:
            logger.error(f"Error removing action from sequence: {str(e)}", exc_info=True)

    def remove_sequence_from_chain(self, sequence_node):
        """Remove a sequence from the chain"""
        logger.debug(f"Removing sequence from chain: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.remove_sequence_from_chain(sequence_node)
            logger.info("Sequence removed successfully")
        except Exception as e:
            logger.error(f"Error removing sequence from chain: {str(e)}", exc_info=True)

    def add_conditional_branch_to_sequence(self, sequence_node):
        """Add a conditional branch to a sequence"""
        logger.debug(f"Adding conditional branch to sequence node: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_sequence(sequence_node)
            logger.info("Conditional branch added to sequence successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch: {str(e)}", exc_info=True)

    def add_conditional_branch_to_llm(self, llm_node):
        """Add a conditional branch to an LLM node"""
        logger.debug(f"Adding conditional branch to LLM node: {llm_node.name() if llm_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_llm(llm_node)
            logger.info("Conditional branch added to LLM successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch to LLM: {str(e)}", exc_info=True)

    def add_conditional_branch_to_chain_import(self, chain_import_node):
        """Add a conditional branch to a Chain Import node"""
        logger.debug(f"Adding conditional branch to Chain Import node: {chain_import_node.name() if chain_import_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_chain_import(chain_import_node)
            logger.info("Conditional branch added to Chain Import successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch to Chain Import: {str(e)}", exc_info=True)

    def add_conditional_branch_to_sequence(self, sequence_node):
        """Add a conditional branch to a sequence"""
        logger.debug(f"Adding conditional branch to sequence node: {sequence_node.name() if sequence_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_sequence(sequence_node)
            logger.info("Conditional branch added to sequence successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch to sequence: {str(e)}", exc_info=True)

    def add_conditional_branch_to_llm(self, llm_node):
        """Add a conditional branch to an LLM"""
        logger.debug(f"Adding conditional branch to LLM node: {llm_node.name() if llm_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_llm(llm_node)
            logger.info("Conditional branch added to LLM successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch to LLM: {str(e)}", exc_info=True)

    def add_conditional_branch_to_chain_import(self, chain_import_node):
        """Add a conditional branch to a Chain Import node"""
        logger.debug(f"Adding conditional branch to Chain Import node: {chain_import_node.name() if chain_import_node else 'None'}")
        try:
            self.node_operations.add_conditional_branch_to_chain_import(chain_import_node)
            logger.info("Conditional branch added to Chain Import successfully")
        except Exception as e:
            logger.error(f"Error adding conditional branch to Chain Import: {str(e)}", exc_info=True)

    def request_delete_selected(self):
        """Delete the selected nodes - the SINGLE entry point shared by the
        Supr key and the drop-to-delete (trash) zone, so both behave
        identically.

        Wrapped like the drop zone's call so a failure is logged, not fatal.
        """
        try:
            self.delete_selected_nodes()
        except Exception as e:
            logger.debug(f"Delete selected failed: {e}")

    def delete_selected_nodes(self):
        """Delete all currently selected nodes using node operations."""
        logger.debug("Deleting selected nodes")
        try:
            selected_nodes = self.node_graph.selected_nodes()
            if not selected_nodes:
                logger.debug("No selected nodes to delete")
                return
            logger.info(f"Deleting {len(selected_nodes)} selected nodes")
            # Iterate and delete via existing type-aware node operations
            for node in list(selected_nodes):
                try:
                    logger.debug(f"Deleting node: {node.name()} ({type(node).__name__})")
                    # Detach the hover button bar FIRST (same as the single-node
                    # delete_node path). Its bar is a child of the node view, and
                    # the manager polls every 100 ms - without this, a stale
                    # entry reaches into the destroyed QGraphicsItem and hard-
                    # crashes the app right after the delete.
                    try:
                        if hasattr(self, 'node_button_manager'):
                            self.node_button_manager.detach(node.id)
                    except Exception:
                        pass
                    self.node_operations.delete_node(node)
                except Exception as inner_e:
                    logger.error(f"Failed to delete node {node.name()}: {inner_e}", exc_info=True)
            # Clear selection after deletion
            try:
                self.node_graph.clear_selection()
            except Exception:
                pass
            logger.info("Selected nodes deleted successfully")
        except Exception as e:
            logger.error(f"Error deleting selected nodes: {str(e)}", exc_info=True)
