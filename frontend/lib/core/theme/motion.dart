import 'package:flutter/widgets.dart';
import 'package:flutter_animate/flutter_animate.dart';

/// True when the OS asks for reduced motion (Android "Remove animations",
/// iOS "Reduce Motion").
bool reduceMotion(BuildContext context) => MediaQuery.maybeDisableAnimationsOf(context) ?? false;

/// Duration that collapses to zero under reduced motion.
Duration motionDuration(BuildContext context, Duration duration) => reduceMotion(context) ? Duration.zero : duration;

extension MotionAware on Widget {
  /// `.animate()` that respects reduced motion: with it on, every effect lands
  /// on its end state immediately (nothing slides, grows, fades or loops).
  Animate animateIn(BuildContext context, {Duration delay = Duration.zero, AnimateCallback? onPlay}) {
    final reduce = reduceMotion(context);
    return animate(
      delay: reduce ? Duration.zero : delay,
      autoPlay: !reduce,
      value: reduce ? 1 : null,
      onPlay: reduce ? null : onPlay,
    );
  }
}
