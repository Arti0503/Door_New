using UnityEngine;
using System;
using System.Collections.Generic;
using System.Text.RegularExpressions;
using UnityEngine.EventSystems;
using UnityEngine.UI;
using RuntimeSceneGizmo;

namespace CCEPL_CAD
{
    public static class ByteConverter
    {
        /// <summary>
        /// Converts a list of 32-bit integers into a raw byte array.
        /// </summary>
        public static byte[] ConvertListToBytes(List<int> list)
        {
            byte[] bytes =
                new byte[list.Count * sizeof(int)];

            Buffer.BlockCopy(
                list.ToArray(),
                0,
                bytes,
                0,
                bytes.Length);

            return bytes;
        }

        /// <summary>
        /// Converts a raw byte array back into an array of 32-bit integers.
        /// </summary>
        public static int[] ConvertBytesToInts(byte[] bytes)
        {
            int[] result =
                new int[bytes.Length / sizeof(int)];

            Buffer.BlockCopy(
                bytes,
                0,
                result,
                0,
                bytes.Length);

            return result;
        }

        /// <summary>
        /// Maps a UI slider value (typically 1 to 10) to an animation playback speed multiplier (1x to 2x).
        /// </summary>
        public static float SliderToSpeed(float sliderValue)
        {
            return Mathf.Lerp(1f, 2f, (sliderValue - 1f) / 9f);
        }

        /// <summary>
        /// Inserts spaces between PascalCase words, acronyms, and alphanumeric transitions for human-readable display.
        /// </summary>
        public static string SplitWords(string input)
        {
            return Regex.Replace(
                input,
                @"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])",
                " ");
        }
    }

    public static class Utils
    {
        public static bool _isDragStartedOnUI = false;
        private static readonly HashSet<int> _activeUIPointers = new HashSet<int>();
        private static bool _isMouseDragStartedOnUI = false;
        private static readonly List<RaycastResult> _raycastResults = new List<RaycastResult>();
        private static PointerEventData _cachedPointerData;

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.BeforeSceneLoad)]
        private static void InitializeCameraUICheck()
        {
            CameraMovement.CustomIsPointerOverUICheck = IsPointerOverUI;
        }

        /// <summary>
        /// Checks if a screen position is over any active UI element or within open UI panels.
        /// </summary>
        public static bool IsPositionOverUI(Vector2 screenPosition)
        {
            var eventSystem = EventSystem.current;
            if (eventSystem != null)
            {
                if (_cachedPointerData == null)
                {
                    _cachedPointerData = new PointerEventData(eventSystem);
                }
                _cachedPointerData.Reset();
                _cachedPointerData.position = screenPosition;
                _raycastResults.Clear();
                eventSystem.RaycastAll(_cachedPointerData, _raycastResults);

                if (_raycastResults.Count > 0)
                {
                    return true;
                }
            }

            // Check if point is within bounds of active UI panels (Tools, Faults, Components)
            if (RefManager.Instance != null && RefManager.Instance.UIReference != null)
            {
                var uiRef = RefManager.Instance.UIReference;
                var uiManager = RefManager.Instance.UIManager;

                bool checkTools = uiManager == null || uiManager.IsToolsOpen;
                bool checkModes = uiManager == null || uiManager.IsModesOpen;

                if (checkTools && IsRectTransformUnderPoint(uiRef.ToolPanel, screenPosition)) return true;
                if (checkModes && IsRectTransformUnderPoint(uiRef.FaultPanel, screenPosition)) return true;
                if (IsRectTransformUnderPoint(uiRef.ComponentPanel, screenPosition)) return true;
            }

            // Also check CustomizedUIBase Canvas if active
            if (CustomizedUIBase.Instance != null && CustomizedUIBase.Instance.CustomUICanvas != null)
            {
                var canvasGroup = CustomizedUIBase.Instance.CustomUICanvas;
                if (canvasGroup.gameObject.activeInHierarchy && canvasGroup.alpha > 0.01f && canvasGroup.blocksRaycasts)
                {
                    var rt = canvasGroup.GetComponent<RectTransform>();
                    if (IsRectTransformUnderPoint(rt, screenPosition)) return true;
                }
            }

            if (eventSystem != null && eventSystem.IsPointerOverGameObject())
            {
                return true;
            }

            return false;
        }

        private static bool IsRectTransformUnderPoint(RectTransform rt, Vector2 screenPoint)
        {
            if (rt == null || !rt.gameObject.activeInHierarchy) return false;
            Canvas canvas = rt.GetComponentInParent<Canvas>();
            Camera cam = (canvas != null && canvas.renderMode != RenderMode.ScreenSpaceOverlay) ? canvas.worldCamera : null;
            return RectTransformUtility.RectangleContainsScreenPoint(rt, screenPoint, cam);
        }

        /// <summary>
        /// Checks if the mouse or touch pointer is currently interacting with or originated on a UI element.
        /// </summary>
        public static bool IsPointerOverUI()
        {
            var eventSystem = EventSystem.current;

            // 1. Mobile Touches
            if (Input.touchCount > 0)
            {
                bool anyTouchOnUI = false;

                for (int i = 0; i < Input.touchCount; i++)
                {
                    Touch touch = Input.GetTouch(i);

                    if (touch.phase == TouchPhase.Began)
                    {
                        bool isOverUI = IsPositionOverUI(touch.position) ||
                                        (eventSystem != null && eventSystem.IsPointerOverGameObject(touch.fingerId));
                        if (isOverUI)
                        {
                            _activeUIPointers.Add(touch.fingerId);
                        }
                        else
                        {
                            _activeUIPointers.Remove(touch.fingerId);
                        }
                    }
                    else if (touch.phase == TouchPhase.Ended || touch.phase == TouchPhase.Canceled)
                    {
                        _activeUIPointers.Remove(touch.fingerId);
                    }

                    if (_activeUIPointers.Contains(touch.fingerId) || IsPositionOverUI(touch.position))
                    {
                        anyTouchOnUI = true;
                    }
                }

                _isDragStartedOnUI = anyTouchOnUI;
                return anyTouchOnUI;
            }

            // Clean up touch pointers if no touches active
            if (_activeUIPointers.Count > 0)
            {
                _activeUIPointers.Clear();
            }

            // 2. Mouse / Editor / PC
            Vector2 mousePos = Input.mousePosition;

            if (Input.GetMouseButtonDown(0))
            {
                _isMouseDragStartedOnUI = IsPositionOverUI(mousePos) ||
                                          (eventSystem != null && eventSystem.IsPointerOverGameObject());
                _isDragStartedOnUI = _isMouseDragStartedOnUI;
            }
            else if (Input.GetMouseButtonUp(0))
            {
                _isMouseDragStartedOnUI = false;
                _isDragStartedOnUI = false;
            }

            if (Input.GetMouseButton(0))
            {
                bool mouseOverUI = _isMouseDragStartedOnUI || IsPositionOverUI(mousePos);
                _isDragStartedOnUI = mouseOverUI;
                return mouseOverUI;
            }

            // When mouse button is not pressed (hovering, or mouse wheel scrolling)
            if (IsPositionOverUI(mousePos))
            {
                return true;
            }

            if (eventSystem != null && eventSystem.IsPointerOverGameObject())
            {
                return true;
            }

            _isDragStartedOnUI = false;
            return false;
        }

        /// <summary>
        /// Determines whether an <see cref="Animator"/> controller contains a parameter with the specified name.
        /// </summary>
        public static bool HasParameter(Animator animator, string parameterName)
        {
            foreach (var param in animator.parameters)
            {
                if (param.name == parameterName)
                    return true;
            }

            return false;
        }
        
        /// <summary>
        /// Finds a child GameObject by name recursively.
        /// </summary>
        public static GameObject FindChildByName(Transform parent, string childName)
        {
            if (parent == null || string.IsNullOrEmpty(childName))
                return null;

            foreach (Transform child in parent)
            {
                if (child.name == childName)
                    return child.gameObject;

                GameObject result = FindChildByName(child, childName);

                if (result != null)
                    return result;
            }

            return null;
        }

        /// <summary>
        /// Finds a child by name and changes its material.
        /// </summary>

        public static (HighLightObject, Material) ChangeChildMaterial(
            this Transform parent,
            string childName,
            Material material)
        {
            if (parent == null || material == null)
                return (null, null);

            var child = FindChildByName(parent, childName);

            if (child == null)
            {
                Debug.LogWarning($"Child '{childName}' not found under '{parent.name}'.");
                return (null, null);
            }

            var renderer = child.GetComponent<Renderer>();

            if (renderer == null)
            {
                Debug.LogWarning($"No Renderer found on '{child.name}'.");
                return (null, null);
            }

            var highLightObject = child.AddComponent<HighLightObject>();
            var instance = MonoBehaviour.Instantiate(material);
            renderer.sharedMaterial = instance;

            return (highLightObject, instance);
        }
    }
}