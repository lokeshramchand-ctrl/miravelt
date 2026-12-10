import 'package:flutter/material.dart';
import 'package:flutter_animate/flutter_animate.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_radius.dart';
import '../../core/theme/app_typography.dart';
import '../../core/theme/motion.dart';

class MiniBarChartEntry {
  const MiniBarChartEntry({required this.label, required this.heightFraction, this.highlighted = false, this.tooltip});
  final String label;
  final double heightFraction; // 0-1
  final bool highlighted;
  final String? tooltip;
}

/// Monthly mini bar chart - neutral bars, the highlighted (current) month in
/// accent with a floating value tag. Bars cap at 44px wide.
class MiniBarChart extends StatelessWidget {
  const MiniBarChart({super.key, required this.entries, this.height = 78});

  final List<MiniBarChartEntry> entries;
  final double height;


  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        SizedBox(
          height: height,
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.end,
            children: [
              for (final entry in entries)
                Expanded(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 2.5),
                    child: Stack(
                      alignment: Alignment.topCenter,
                      clipBehavior: Clip.none,
                      children: [
                        if (entry.highlighted && entry.tooltip != null)
                          Positioned(
                            top: -22,
                            child: Container(
                              padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 3),
                              decoration: BoxDecoration(color: AppColors.accent, borderRadius: BorderRadius.circular(AppRadius.chip - 4)),
                              child: Text(entry.tooltip!, style: AppTypography.badge.copyWith(color: AppColors.accentInk)),
                            ),
                          ),
                        Align(
                          alignment: Alignment.bottomCenter,
                          child: FractionallySizedBox(
                            heightFactor: entry.heightFraction.clamp(0.02, 1),
                            child: Container(
                              // A bar stays bar-shaped even when only one or two months exist.
                              constraints: const BoxConstraints(maxWidth: 44),
                              decoration: BoxDecoration(
                                color: entry.highlighted ? AppColors.accent : AppColors.surface3,
                                borderRadius: const BorderRadius.vertical(top: Radius.circular(6)),
                              ),
                            ).animateIn(context).scaleY(begin: 0, end: 1, alignment: Alignment.bottomCenter, duration: 420.ms, curve: const Cubic(0.2, 0.8, 0.2, 1)),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
            ],
          ),
        ),
        const SizedBox(height: 8),
        Row(
          children: [
            for (final entry in entries)
              Expanded(
                child: Text(
                  entry.label,
                  textAlign: TextAlign.center,
                  style: AppTypography.caption.copyWith(color: AppColors.textMuted),
                ),
              ),
          ],
        ),
      ],
    );
  }
}
