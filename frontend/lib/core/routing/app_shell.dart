import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../theme/app_colors.dart';
import '../../features/app_update/presentation/app_update_controller.dart';
import '../../features/app_update/presentation/app_update_sheet.dart';
import '../../features/app_update/presentation/app_update_state.dart';
import '../../shared/widgets/bottom_tab_bar.dart';

/// Hosts the 3-tab shell (Overview/Signals/Activity) above the docked
/// [BottomTabBar].
class AppShell extends ConsumerStatefulWidget {
  const AppShell({super.key, required this.navigationShell});

  final StatefulNavigationShell navigationShell;

  @override
  ConsumerState<AppShell> createState() => _AppShellState();
}

class _AppShellState extends ConsumerState<AppShell> {
  static const _tabs = [
    NavTabSpec(label: 'Overview', icon: Icons.space_dashboard_outlined, activeIcon: Icons.space_dashboard_rounded),
    NavTabSpec(label: 'Signals', icon: Icons.bolt_outlined, activeIcon: Icons.bolt_rounded),
    NavTabSpec(label: 'Activity', icon: Icons.receipt_long_outlined, activeIcon: Icons.receipt_long_rounded),
  ];

  @override
  void initState() {
    super.initState();
    // Fire-and-forget, once per app launch (this shell is only ever built
    // once - go_router keeps it alive across tab switches). Never blocks
    // navigation: the check runs after the first frame and only surfaces a
    // sheet if it finds something newer than the installed build.
    WidgetsBinding.instance.addPostFrameCallback((_) {
      ref.read(appUpdateControllerProvider.notifier).checkForUpdate();
    });
  }

  @override
  Widget build(BuildContext context) {
    ref.listen(appUpdateControllerProvider, (previous, next) {
      if (next.stage == AppUpdateStage.available && previous?.stage != AppUpdateStage.available) {
        showAppUpdateSheet(context);
      }
    });

    return Scaffold(
      backgroundColor: AppColors.bg,
      // The bar floats over the content; extendBody hands its height to the
      // tabs as MediaQuery.padding.bottom so their scroll padding clears it.
      extendBody: true,
      body: widget.navigationShell,
      bottomNavigationBar: BottomTabBar(
        tabs: _tabs,
        currentIndex: widget.navigationShell.currentIndex,
        onTap: (index) => widget.navigationShell.goBranch(index, initialLocation: index == widget.navigationShell.currentIndex),
      ),
    );
  }
}
