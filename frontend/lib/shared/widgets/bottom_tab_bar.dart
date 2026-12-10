import 'package:flutter/material.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_typography.dart';

class NavTabSpec {
  const NavTabSpec({required this.label, required this.icon, required this.activeIcon});
  final String label;
  final IconData icon;
  final IconData activeIcon;
}

/// The docked 3-tab bar (Overview / Signals / Activity). Every tab shows its
/// icon and label; the active one gets a filled icon on an accent-tint pill.
class BottomTabBar extends StatelessWidget {
  const BottomTabBar({super.key, required this.tabs, required this.currentIndex, required this.onTap});

  final List<NavTabSpec> tabs;
  final int currentIndex;
  final ValueChanged<int> onTap;

  @override
  Widget build(BuildContext context) {
    return DecoratedBox(
      decoration: BoxDecoration(
        color: AppColors.surface,
        border: Border(top: BorderSide(color: AppColors.hairline)),
      ),
      child: SafeArea(
        top: false,
        child: SizedBox(
          height: 68,
          child: Row(
            children: [
              for (var i = 0; i < tabs.length; i++)
                Expanded(child: _Tab(spec: tabs[i], selected: i == currentIndex, onTap: () => onTap(i))),
            ],
          ),
        ),
      ),
    );
  }
}

class _Tab extends StatelessWidget {
  const _Tab({required this.spec, required this.selected, required this.onTap});
  final NavTabSpec spec;
  final bool selected;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return Semantics(
      button: true,
      selected: selected,
      excludeSemantics: true,
      label: spec.label,
      child: InkResponse(
        onTap: onTap,
        containedInkWell: true,
        highlightShape: BoxShape.rectangle,
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            AnimatedContainer(
              duration: const Duration(milliseconds: 200),
              curve: Curves.easeOut,
              width: 60,
              height: 32,
              decoration: BoxDecoration(
                color: selected ? AppColors.accentTint : Colors.transparent,
                borderRadius: BorderRadius.circular(100),
              ),
              child: Icon(selected ? spec.activeIcon : spec.icon, size: 22, color: selected ? AppColors.accent : AppColors.textMuted),
            ),
            const SizedBox(height: 4),
            Text(
              spec.label,
              style: AppTypography.captionStrong.copyWith(color: selected ? AppColors.text : AppColors.textMuted),
            ),
          ],
        ),
      ),
    );
  }
}
