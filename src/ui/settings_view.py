"""
WinCro 설정 화면 모듈

애플리케이션 설정을 위한 UI를 제공합니다.
"""

import json
import copy
import tkinter as tk
import threading
import customtkinter as ctk
from types import SimpleNamespace
from typing import Optional
from pathlib import Path

from ..utils.logger import get_logger
from ..utils.config import get_config, save_config, config_manager
from ..utils.json_utils import load_json_file
from ..utils.plan_sequence_groups import (
    add_or_update_group_entry,
    make_plan_sequence_group,
    mirror_active_group_to_legacy,
    normalize_plan_sequence_groups,
    normalize_repeat_count,
    read_plan_repeat_count,
    write_plan_repeat_count,
)
from ..utils.app_identity import (
    PRIMARY_APP_NAME,
    get_startup_entry_name,
)
from ..utils.startup_registry import (
    get_auto_start_entry_candidates,
    sync_auto_start_registry,
)
from ..utils.discord_notifier import (
    DiscordAlert,
    is_valid_discord_webhook_url,
    send_discord_alert_async,
)
from ..i18n import SETTINGS, BUTTONS, MESSAGES
from .main_window import BaseView, COLORS
from .theme import IOS_FONTS, IOS_METRICS
from .text_overflow import truncate_ui_text

logger = get_logger(__name__)


class SettingsView(BaseView):
    """
    설정 화면 클래스

    애플리케이션 설정을 위한 UI를 제공합니다.
    """

    def __init__(self, parent, **kwargs):
        """설정 뷰 초기화"""
        super().__init__(parent, **kwargs)

        self._stop_flag = threading.Event()
        self._active_threads: list = []
        config = get_config()
        # 업데이트 위젯 생성 전에도 핸들러가 안전하게 참조할 수 있도록 기본 변수는 먼저 만든다.
        self._github_repo_var = ctk.StringVar(value=getattr(config.update, "github_repo", ""))
        self._auto_update_var = ctk.BooleanVar(value=bool(getattr(config.update, "auto_check", False)))

        from ..app import get_thread_pool

        # Read the picker catalogue in parallel with widget construction.
        self._auto_run_plan_list = []
        self._catalogue = get_thread_pool().submit(self._load_plan_list)
        self._setup_ui()
        self._queue_layout(self._finish_layout)

    def _finish_layout(self):
        self._load_settings()
        self._apply_catalogue()
        self.after(500, self._scan_com_ports)
        self.after(1500, self._auto_connect_arduino)

    def _apply_catalogue(self):
        if self._stop_flag.is_set():
            return
        if not self._catalogue.done():
            self.after(40, self._apply_catalogue)
            return
        try:
            self._auto_run_plan_list = self._catalogue.result()
        except Exception:
            logger.exception("자동실행 목록을 읽지 못했습니다.")
        names = [entry["name"] for entry in self._auto_run_plan_list] or ["(플랜 없음)"]
        self._names_by_file = {}
        for entry in self._auto_run_plan_list:
            self._names_by_file.setdefault(Path(entry["path"]).name, entry["name"])
        self._seq_plan_add_dropdown.configure(values=names)
        self._seq_plan_add_var.set(names[0])
        self._seq_render_entries()


    def cleanup(self) -> None:
        """리소스 정리 - 백그라운드 스레드 중지 (논블로킹)"""
        self._stop_flag.set()
        # 스레드 join을 별도 데몬 스레드에서 수행하여 UI 차단 방지
        threads_to_join = list(self._active_threads)
        self._active_threads.clear()
        if threads_to_join:
            import threading
            def _join_all():
                for t in threads_to_join:
                    try:
                        t.join(timeout=1.0)
                    except Exception:
                        pass
            threading.Thread(target=_join_all, daemon=True).start()

    def _post_ui(self, callback, delay_ms: int = 0) -> None:
        """Post a UI callback only while this view is still alive."""
        if self._stop_flag.is_set():
            return
        try:
            self.after(delay_ms, callback)
        except (tk.TclError, RuntimeError):
            # Background workers can finish after the view/window has closed.
            return

    def _setup_ui(self) -> None:
        """UI 구성"""
        # 메인 컨테이너
        main_frame = ctk.CTkFrame(self, fg_color="transparent")
        main_frame.pack(fill="both", expand=True, padx=8, pady=8)

        # 그리드 설정: 일반/재생은 크게 유지하고, 하단 업데이트 영역은 작게 고정한다.
        main_frame.grid_columnconfigure(0, weight=1, uniform="col")
        main_frame.grid_rowconfigure(0, weight=2)
        main_frame.grid_rowconfigure(1, weight=5)
        main_frame.grid_rowconfigure(2, weight=0, minsize=96)  # 업데이트 설정 행
        main_frame.grid_rowconfigure(3, weight=0)  # 저장 버튼 행 (고정)

        # 상단: 일반 설정
        general_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        general_frame.grid(row=0, column=0, sticky="nsew", padx=0, pady=(0, 6))
        self._setup_general_settings(general_frame)

        # 하단: 재생 설정
        player_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        player_frame.grid(row=1, column=0, sticky="nsew", padx=0, pady=(0, 6))
        self._setup_player_settings(player_frame)

        # 업데이트 설정
        update_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        update_frame.grid(row=2, column=0, sticky="ew", padx=0, pady=(0, 6))
        self._queue_layout(lambda: self._setup_update_settings(update_frame))

        # 저장 버튼
        save_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        save_frame.grid(row=3, column=0, sticky="nsew", padx=0, pady=(4, 0))
        self._queue_layout(self._setup_save_button, save_frame)

    def _setup_general_settings(self, parent) -> None:
        """일반 설정 섹션"""
        card = self.create_card(parent, title=SETTINGS["general"])
        card.pack(fill="both", expand=True)

        # 스크롤 가능한 프레임
        scroll_frame = ctk.CTkScrollableFrame(
            card,
            fg_color="transparent",
            scrollbar_button_color=COLORS["border"],
            scrollbar_button_hover_color=COLORS["accent"],
        )
        scroll_frame.pack(fill="both", expand=True, padx=5, pady=5)

        self._queue_layout(self._identity_options, scroll_frame)
        self._queue_layout(self._window_options, scroll_frame)
        self._queue_layout(self._shutdown_options, scroll_frame)
        self._queue_layout(lambda: self._setup_discord_notification_settings(scroll_frame))
        self._queue_layout(self._admin_options, scroll_frame)
        self._queue_layout(self._arduino_options, scroll_frame)
        self._queue_layout(self._port_options, scroll_frame)

    def _identity_options(self, scroll_frame):
        # 프로그램 이름 섹션
        name_label = ctk.CTkLabel(
            scroll_frame,
            text="프로그램 이름",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        name_label.pack(anchor="w", padx=10, pady=(5, 5))

        name_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        name_frame.pack(fill="x", padx=10, pady=(0, 5))

        self._app_name_var = ctk.StringVar()
        app_name_entry = ctk.CTkEntry(
            name_frame,
            textvariable=self._app_name_var,
            placeholder_text=PRIMARY_APP_NAME,
            width=200,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        )
        app_name_entry.pack(side="left")

        ctk.CTkLabel(
            name_frame,
            text="  ",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        ).pack(side="left")

        # PC 번호는 각 컴퓨터 식별용 로컬 설정이다. 배포 기본값으로 강제하지 않는다.
        pc_number_label = ctk.CTkLabel(
            scroll_frame,
            text="PC 번호",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        pc_number_label.pack(anchor="w", padx=10, pady=(10, 5))

        pc_number_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        pc_number_frame.pack(fill="x", padx=10, pady=(0, 5))

        self._pc_number_var = ctk.StringVar()
        ctk.CTkEntry(
            pc_number_frame,
            textvariable=self._pc_number_var,
            placeholder_text="예: 1, 02, A-3",
            width=160,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left", padx=(0, 8))

        ctk.CTkLabel(
            pc_number_frame,
            text="각 PC에서 직접 지정하는 식별값입니다. 업데이트 시 덮어쓰지 않습니다.",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        ).pack(side="left")

    def _window_options(self, scroll_frame):
        # 창 모드 섹션
        mode_label = ctk.CTkLabel(
            scroll_frame,
            text="창 모드",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        mode_label.pack(anchor="w", padx=10, pady=(10, 5))

        mode_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        mode_frame.pack(fill="x", padx=10, pady=(0, 5))

        self._window_mode_var = ctk.StringVar()
        window_mode_combo = ctk.CTkComboBox(
            mode_frame,
            values=["플레이 모드", "에디터 모드"],
            variable=self._window_mode_var,
            width=150,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            dropdown_fg_color=COLORS["bg_card"],
            dropdown_hover_color=COLORS["bg_dark"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        )
        window_mode_combo.pack(side="left")

        ctk.CTkLabel(
            mode_frame,
            text="  (플레이 모드: 간편 실행)",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        ).pack(side="left")

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=10)

        # 체크박스 프레임
        options_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        options_frame.pack(fill="x", padx=10, pady=(0, 10))

        # 실행 전 확인
        self._confirm_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            options_frame, SETTINGS["confirm_before_run"], self._confirm_var,
            help_text="실행 시 확인창 표시"
        )

        # 실행 시 최소화
        self._minimize_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            options_frame, SETTINGS["minimize_on_run"], self._minimize_var,
            help_text="자동화 중 창 숨기기"
        )

        # 툴팁 표시
        self._tooltips_var = ctk.BooleanVar()
        self._create_checkbox(
            options_frame, SETTINGS["show_tooltips"], self._tooltips_var
        )

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=5)

    def _shutdown_options(self, scroll_frame):
        # PC 자동종료 예약
        shutdown_card = ctk.CTkFrame(
            scroll_frame,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["card_radius_compact"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["border"],
        )
        shutdown_card.pack(fill="x", padx=10, pady=(4, 10))

        shutdown_header = ctk.CTkFrame(shutdown_card, fg_color="transparent")
        shutdown_header.pack(fill="x", padx=12, pady=(10, 4))

        ctk.CTkLabel(
            shutdown_header,
            text="PC 자동종료 예약",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left")

        self._shutdown_status_label = ctk.CTkLabel(
            shutdown_header,
            text="상태 확인 중",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=COLORS["text_muted"],
        )
        self._shutdown_status_label.pack(side="right")

        self._shutdown_enabled_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            shutdown_card,
            "매일 PC 자동종료 · 1분 전 Edge 창 닫기",
            self._shutdown_enabled_var,
            help_text="윈크로를 꺼도 작동합니다. OFF로 저장하면 두 예약 모두 해제됩니다.",
        )

        shutdown_time_row = ctk.CTkFrame(shutdown_card, fg_color="transparent")
        shutdown_time_row.pack(fill="x", padx=12, pady=(2, 10))

        ctk.CTkLabel(
            shutdown_time_row,
            text="종료 시간",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", padx=(0, 8))

        self._shutdown_time_var = ctk.StringVar(value="00:00")
        ctk.CTkEntry(
            shutdown_time_row,
            textvariable=self._shutdown_time_var,
            width=72,
            height=30,
            fg_color=COLORS["bg_card"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left", padx=(0, 12))

        self._shutdown_force_var = ctk.BooleanVar()
        ctk.CTkCheckBox(
            shutdown_time_row,
            text="실행 중 프로그램 강제 종료",
            variable=self._shutdown_force_var,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        ).pack(side="left")

    def _admin_options(self, scroll_frame):
        admin_label = ctk.CTkLabel(
            scroll_frame,
            text="관리자 권한",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        admin_label.pack(anchor="w", padx=10, pady=(5, 5))

        # 관리자 상태 표시 프레임
        admin_status_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        admin_status_frame.pack(fill="x", padx=10, pady=(0, 5))

        # 현재 상태 레이블
        from ..utils.admin import is_admin
        status_text = "관리자 권한으로 실행 중" if is_admin() else "일반 권한으로 실행 중"
        status_color = COLORS["success"] if is_admin() else COLORS["text_muted"]

        self._admin_status_label = ctk.CTkLabel(
            admin_status_frame,
            text=f"현재: {status_text}",
            font=ctk.CTkFont(size=11),
            text_color=status_color,
        )
        self._admin_status_label.pack(side="left")

        # 관리자로 재시작 버튼 (관리자가 아닐 때만 표시)
        if not is_admin():
            self._restart_admin_btn = ctk.CTkButton(
                admin_status_frame,
                text="관리자로 재시작",
                command=self._restart_as_admin,
                width=100,
                height=26,
                fg_color=COLORS["warning"],
                hover_color=COLORS["confidence_amber_hover"],
                text_color=COLORS["bg_content"],
                font=ctk.CTkFont(size=11),
            )
            self._restart_admin_btn.pack(side="right")

        # 관리자 권한 옵션 프레임
        admin_options = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        admin_options.pack(fill="x", padx=10, pady=(0, 5))

        # 시작 시 관리자 권한으로 실행
        self._run_as_admin_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            admin_options, "시작 시 관리자 권한 요청", self._run_as_admin_var,
            help_text="앱 시작 시 UAC 권한 상승"
        )

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=5)

    def _arduino_options(self, scroll_frame):
        # 아두이노 설정 레이블
        arduino_label = ctk.CTkLabel(
            scroll_frame,
            text="아두이노 (HID 입력)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        arduino_label.pack(anchor="w", padx=10, pady=(5, 5))

        # 아두이노 체크박스 프레임
        arduino_options = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        arduino_options.pack(fill="x", padx=10, pady=(0, 5))

        # 아두이노 사용
        self._arduino_enabled_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            arduino_options, "아두이노 사용", self._arduino_enabled_var,
            help_text="하드웨어 입력 (안티치트 우회)"
        )

        # 자동 연결
        self._arduino_auto_var = ctk.BooleanVar()
        self._create_checkbox(arduino_options, "시작 시 자동 연결", self._arduino_auto_var)

        self._arduino_require_playback_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            arduino_options, "아두이노 활성시 재생", self._arduino_require_playback_var,
            help_text="켜면 아두이노가 연결되지 않은 상태에서는 재생을 시작하지 않습니다"
        )

        self._arduino_strict_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            arduino_options, "아두이노 전용 입력", self._arduino_strict_var,
            help_text="클릭/키/스크롤은 소프트웨어 fallback 없이 Arduino HID를 우선 사용합니다. 마우스 이동은 현재 소프트웨어 이동을 유지합니다"
        )

    def _port_options(self, scroll_frame):
        # COM 포트 설정 그리드
        arduino_grid = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        arduino_grid.pack(fill="x", padx=10, pady=(0, 5))

        # COM 포트 선택
        self.create_label(arduino_grid, text="COM 포트", style="caption").grid(
            row=0, column=0, padx=(0, 10), pady=4, sticky="w"
        )

        self._arduino_port_var = ctk.StringVar()
        self._arduino_port_combo = ctk.CTkComboBox(
            arduino_grid,
            values=[""],
            variable=self._arduino_port_var,
            width=100,
            height=28,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            dropdown_fg_color=COLORS["bg_card"],
            dropdown_hover_color=COLORS["bg_dark"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        )
        self._arduino_port_combo.grid(row=0, column=1, pady=4, sticky="w")

        # 포트 스캔 버튼
        scan_btn = ctk.CTkButton(
            arduino_grid,
            text="스캔",
            command=self._scan_com_ports,
            width=50,
            height=28,
            fg_color=COLORS["bg_card"],
            hover_color=COLORS["accent"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
        )
        scan_btn.grid(row=0, column=2, padx=(5, 0), pady=4)

        # Baud Rate 선택
        self.create_label(arduino_grid, text="Baud Rate", style="caption").grid(
            row=1, column=0, padx=(0, 10), pady=4, sticky="w"
        )

        self._arduino_baud_var = ctk.StringVar()
        baud_combo = ctk.CTkComboBox(
            arduino_grid,
            values=["9600", "19200", "38400", "57600", "115200"],
            variable=self._arduino_baud_var,
            width=100,
            height=28,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            dropdown_fg_color=COLORS["bg_card"],
            dropdown_hover_color=COLORS["bg_dark"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        )
        baud_combo.grid(row=1, column=1, pady=4, sticky="w")

        # 연결 테스트 버튼
        self._arduino_test_btn = ctk.CTkButton(
            arduino_grid,
            text="테스트",
            command=self._test_arduino_connection,
            width=50,
            height=28,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
        )
        self._arduino_test_btn.grid(row=1, column=2, padx=(5, 0), pady=4)

        # 연결 상태 표시 프레임
        status_frame = ctk.CTkFrame(
            scroll_frame,
            fg_color=COLORS["bg_dark"],
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        status_frame.pack(fill="x", padx=10, pady=(5, 10))

        status_inner = ctk.CTkFrame(status_frame, fg_color="transparent")
        status_inner.pack(fill="x", padx=10, pady=8)

        # 상태 인디케이터 (원형)
        self._arduino_status_dot = ctk.CTkLabel(
            status_inner,
            text="●",
            font=ctk.CTkFont(size=14),
            text_color=COLORS["text_muted"],
            width=20,
        )
        self._arduino_status_dot.pack(side="left")

        # 상태 텍스트
        self._arduino_status_label = ctk.CTkLabel(
            status_inner,
            text="연결 안됨",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_muted"],
        )
        self._arduino_status_label.pack(side="left", padx=(5, 0))

        # 연결/해제 버튼
        self._arduino_connect_btn = ctk.CTkButton(
            status_inner,
            text="연결",
            command=self._toggle_arduino_connection,
            width=60,
            height=26,
            fg_color=COLORS["success"],
            hover_color=COLORS["green_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
        )
        self._arduino_connect_btn.pack(side="right")

        # 펌웨어 업로드 버튼
        self._arduino_upload_btn = ctk.CTkButton(
            status_inner,
            text="펌웨어 업로드",
            command=self._upload_arduino_firmware,
            width=90,
            height=26,
            fg_color=COLORS["accent"],
            hover_color=COLORS["hover_blue"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
        )
        self._arduino_upload_btn.pack(side="right", padx=(0, 5))

        # 아두이노 연결 객체
        self._arduino_serial = None

    def _setup_discord_notification_settings(self, parent) -> None:
        """디스코드 웹훅 알림 설정."""
        card = ctk.CTkFrame(
            parent,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["card_radius_compact"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["border"],
        )
        card.pack(fill="x", padx=10, pady=(0, 10))

        header = ctk.CTkFrame(card, fg_color="transparent")
        header.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(
            header,
            text="디스코드 휴대폰 알림",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left")

        self._discord_test_status_label = ctk.CTkLabel(
            header,
            text="OFF",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=COLORS["text_muted"],
        )
        self._discord_test_status_label.pack(side="right")

        self._discord_enabled_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            card,
            "디스코드 알림 사용",
            self._discord_enabled_var,
            help_text="웹훅 URL은 이 PC의 config.json에만 저장됩니다.",
        )

        url_row = ctk.CTkFrame(card, fg_color="transparent")
        url_row.pack(fill="x", padx=12, pady=(2, 6))
        ctk.CTkLabel(
            url_row,
            text="웹훅 URL",
            width=72,
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", padx=(0, 8))
        self._discord_webhook_var = ctk.StringVar()
        ctk.CTkEntry(
            url_row,
            textvariable=self._discord_webhook_var,
            placeholder_text="https://discord.com/api/webhooks/...",
            height=30,
            fg_color=COLORS["bg_card"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            show="*",
        ).pack(side="left", fill="x", expand=True, padx=(0, 8))

        self._discord_test_btn = ctk.CTkButton(
            url_row,
            text="테스트",
            command=self._test_discord_notification,
            width=72,
            height=30,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._discord_test_btn.pack(side="left")

        option_row = ctk.CTkFrame(card, fg_color="transparent")
        option_row.pack(fill="x", padx=12, pady=(0, 10))

        self._discord_notify_stuck_var = ctk.BooleanVar()
        ctk.CTkCheckBox(
            option_row,
            text="장시간 멈춤",
            variable=self._discord_notify_stuck_var,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        ).pack(side="left", padx=(0, 12))

        self._discord_notify_failure_var = ctk.BooleanVar()
        ctk.CTkCheckBox(
            option_row,
            text="실패/비정상 중단",
            variable=self._discord_notify_failure_var,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12),
        ).pack(side="left", padx=(0, 16))

        ctk.CTkLabel(
            option_row,
            text="멈춤 감지",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", padx=(0, 6))
        self._discord_stuck_seconds_var = ctk.StringVar(value="180")
        ctk.CTkEntry(
            option_row,
            textvariable=self._discord_stuck_seconds_var,
            width=58,
            height=28,
            fg_color=COLORS["bg_card"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left", padx=(0, 4))
        ctk.CTkLabel(
            option_row,
            text="초",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_muted"],
        ).pack(side="left", padx=(0, 14))

        ctk.CTkLabel(
            option_row,
            text="재알림",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", padx=(0, 6))
        self._discord_cooldown_seconds_var = ctk.StringVar(value="300")
        ctk.CTkEntry(
            option_row,
            textvariable=self._discord_cooldown_seconds_var,
            width=58,
            height=28,
            fg_color=COLORS["bg_card"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left", padx=(0, 4))
        ctk.CTkLabel(
            option_row,
            text="초",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_muted"],
        ).pack(side="left")

    def _test_discord_notification(self) -> None:
        """현재 입력값으로 디스코드 테스트 알림을 보낸다."""
        url = self._discord_webhook_var.get().strip()
        if not is_valid_discord_webhook_url(url):
            self._discord_test_status_label.configure(text="URL 확인 필요", text_color=COLORS["error"])
            self._show_message("디스코드 알림", "Discord 웹훅 URL을 먼저 정확히 입력하세요.")
            return

        self._discord_test_btn.configure(state="disabled", text="전송 중")
        self._discord_test_status_label.configure(text="전송 중", text_color=COLORS["warning"])

        pc_number = self._pc_number_var.get().strip()
        alert = DiscordAlert(
            title="WinCro 테스트 알림",
            description="디스코드 웹훅 연동 테스트입니다.",
            pc_number=pc_number,
            fields=(
                ("상태", "환경설정에서 보낸 테스트 알림"),
            ),
        )

        def _on_complete(result) -> None:
            def _apply_result() -> None:
                try:
                    self._discord_test_btn.configure(state="normal", text="테스트")
                    if result.ok:
                        self._discord_test_status_label.configure(text="테스트 성공", text_color=COLORS["success"])
                    else:
                        self._discord_test_status_label.configure(text="테스트 실패", text_color=COLORS["error"])
                        logger.warning(f"[디스코드알림] 테스트 전송 실패: {result.status} {result.detail}")
                except (tk.TclError, RuntimeError):
                    pass

            try:
                self._post_ui(_apply_result)
            except (tk.TclError, RuntimeError):
                pass

        thread = send_discord_alert_async(url, alert, on_complete=_on_complete)
        self._active_threads = [t for t in self._active_threads if t.is_alive()]
        self._active_threads.append(thread)

    def _setup_recording_settings(self, parent) -> None:
        """녹화 설정 섹션"""
        card = self.create_card(parent, title=SETTINGS["recording"])
        card.pack(fill="both", expand=True)

        # 스크롤 가능한 프레임
        scroll_frame = ctk.CTkScrollableFrame(
            card,
            fg_color="transparent",
            scrollbar_button_color=COLORS["border"],
            scrollbar_button_hover_color=COLORS["accent"],
        )
        scroll_frame.pack(fill="both", expand=True, padx=5, pady=5)

        # 설정 그리드
        grid_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        grid_frame.pack(fill="x", padx=10, pady=(0, 10))

        # FPS
        self._fps_var = ctk.StringVar()
        self._create_setting_row_with_help(
            grid_frame, "FPS", self._fps_var, ["15", "30", "60"], row=0,
            help_text="초당 캡처 횟수"
        )

        # 화질
        self._quality_var = ctk.StringVar()
        self._create_setting_row_with_help(
            grid_frame, "화질", self._quality_var, ["low", "medium", "high"], row=1,
            help_text="low=작음, high=선명"
        )

        # 체크박스 프레임
        options_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        options_frame.pack(fill="x", padx=10, pady=(0, 10))

        # 마우스 커서 포함
        self._cursor_var = ctk.BooleanVar()
        self._create_checkbox(options_frame, "마우스 커서 포함", self._cursor_var)

        # 입력 로그 저장
        self._input_log_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            options_frame, "입력 로그 저장", self._input_log_var,
            help_text="자동화 분석에 필요"
        )

    def _setup_player_settings(self, parent) -> None:
        """재생 설정 섹션"""
        card = self.create_card(parent, title=SETTINGS["playback"])
        card.pack(fill="both", expand=True)

        # 스크롤 가능한 프레임
        scroll_frame = ctk.CTkScrollableFrame(
            card,
            fg_color="transparent",
            scrollbar_button_color=COLORS["border"],
            scrollbar_button_hover_color=COLORS["accent"],
        )
        scroll_frame.pack(fill="both", expand=True, padx=5, pady=5)

        self._queue_layout(self._playback_options, scroll_frame)
        self._queue_layout(self._startup_options, scroll_frame)
        self._queue_layout(self._group_options, scroll_frame)

    def _playback_options(self, scroll_frame):
        # 설정 그리드
        grid_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        grid_frame.pack(fill="x", padx=10, pady=(0, 10))

        # 기본 실행 속도
        self._speed_var = ctk.StringVar()
        self._create_setting_row_with_help(
            grid_frame,
            "실행 속도",
            self._speed_var,
            ["0.5", "0.75", "1.0", "1.25", "1.5", "2.0"],
            row=0,
            help_text="0.5=느림, 1.0=보통, 2.0=빠름"
        )

        # 기본 대기 시간
        self._wait_var = ctk.StringVar()
        self._create_entry_row_with_help(
            grid_frame, "대기시간(ms)", self._wait_var, row=1,
            help_text="동작 후 대기 (1000=1초)"
        )

        # 재시도 횟수
        self._retry_var = ctk.StringVar()
        self._create_entry_row_with_help(
            grid_frame, "재시도 횟수", self._retry_var, row=2,
            help_text="실패 시 재시도"
        )

        # 긴급 중지 키
        self._stop_key_var = ctk.StringVar()
        self._create_setting_row_with_help(
            grid_frame,
            "중지 키",
            self._stop_key_var,
            ["escape", "f12", "pause"],
            row=3,
            help_text="2번 누르면 즉시 중지"
        )

    def _startup_options(self, scroll_frame):
        # PC별 호박 액션 옵션
        pumpkin_options = ctk.CTkFrame(
            scroll_frame,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["control_radius"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["separator"],
        )
        pumpkin_options.pack(fill="x", padx=10, pady=(4, 5))

        pumpkin_header = ctk.CTkFrame(pumpkin_options, fg_color="transparent")
        pumpkin_header.pack(fill="x", padx=10, pady=(8, 3))

        ctk.CTkLabel(
            pumpkin_header,
            text="호박 액션",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left")

        self._pumpkin_action_enabled_var = ctk.BooleanVar(value=True)
        self._pumpkin_action_enabled_checkbox = ctk.CTkCheckBox(
            pumpkin_header,
            text="사용",
            variable=self._pumpkin_action_enabled_var,
            width=62,
            height=24,
            checkbox_width=22,
            checkbox_height=22,
            corner_radius=IOS_METRICS["control_radius_small"],
            border_width=2,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            border_color=COLORS["button_border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._pumpkin_action_enabled_checkbox.pack(side="left", padx=(12, 0))
        ctk.CTkLabel(
            pumpkin_options,
            text="OFF면 이름이 정확히 '호박'인 액션만 건너뜁니다",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        ).pack(anchor="w", padx=10, pady=(0, 8))

        # 로그인 횟수는 호박 설정과 독립된 PC별 옵션이다.
        login_options = ctk.CTkFrame(
            scroll_frame,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["control_radius"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["separator"],
        )
        login_options.pack(fill="x", padx=10, pady=(5, 8))

        login_repeat_frame = ctk.CTkFrame(login_options, fg_color="transparent")
        login_repeat_frame.pack(fill="x", padx=10, pady=8)
        ctk.CTkLabel(
            login_repeat_frame,
            text="로그인 횟수",
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left", padx=(0, 12))
        self._login_action_repeat_count_var = ctk.StringVar(value="4")
        self._login_action_repeat_count_entry = ctk.CTkEntry(
            login_repeat_frame,
            textvariable=self._login_action_repeat_count_var,
            width=62,
            height=32,
            justify="center",
            fg_color=COLORS["bg_elevated"],
            border_color=COLORS["warning"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        self._login_action_repeat_count_entry.pack(side="left")

        login_stepper = ctk.CTkFrame(login_repeat_frame, fg_color="transparent", width=28, height=32)
        login_stepper.pack(side="left", padx=(4, 8))
        login_stepper.pack_propagate(False)
        ctk.CTkButton(
            login_stepper,
            text="▲",
            width=28,
            height=15,
            corner_radius=IOS_METRICS["control_radius_small"],
            fg_color=COLORS["warning"],
            hover_color=COLORS["confidence_amber_hover"],
            text_color=COLORS["text_on_accent"],
            font=ctk.CTkFont(size=9, weight="bold"),
            command=lambda: self._adjust_login_action_repeat_count(1),
        ).pack(fill="x", pady=(0, 1))
        ctk.CTkButton(
            login_stepper,
            text="▼",
            width=28,
            height=15,
            corner_radius=IOS_METRICS["control_radius_small"],
            fg_color=COLORS["bg_elevated"],
            hover_color=COLORS["bg_card_hover"],
            border_width=2,
            border_color=COLORS["button_border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=9, weight="bold"),
            command=lambda: self._adjust_login_action_repeat_count(-1),
        ).pack(fill="x")
        ctk.CTkLabel(
            login_repeat_frame,
            text="회  ·  이름이 정확히 '로그인횟수'인 액션에 적용",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        ).pack(side="left")

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=10)

        # 시작 설정
        start_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        start_frame.pack(fill="x", padx=10)

        self._auto_start_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            start_frame,
            "윈도우 시작시 자동실행",
            self._auto_start_var,
            help_text="PC 부팅시 자동 시작"
        )

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=10)

    def _group_options(self, scroll_frame):
        # 자동실행 그룹 설정
        seq_label = ctk.CTkLabel(
            scroll_frame,
            text="자동실행 그룹",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        seq_label.pack(anchor="w", padx=10)

        seq_auto_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        seq_auto_frame.pack(fill="x", padx=10, pady=(5, 5))

        self._auto_run_enabled_var = ctk.BooleanVar()
        self._create_checkbox_with_help(
            seq_auto_frame,
            "프로그램 시작 시 자동실행",
            self._auto_run_enabled_var,
            help_text="앱 시작 시 선택된 그룹만 자동 실행"
        )

        self._seq_groups = []
        self._seq_active_group_id = ""
        self._seq_selected_group_index = 0
        self._seq_selected_entry_index = 0

        seq_shell = ctk.CTkFrame(
            scroll_frame,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["card_radius"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["border"],
        )
        seq_shell.pack(fill="x", padx=10, pady=(0, 10))
        seq_shell.grid_columnconfigure(0, weight=1)
        seq_shell.grid_columnconfigure(1, weight=2)

        group_panel = ctk.CTkFrame(
            seq_shell,
            fg_color=COLORS["bg_elevated"],
            corner_radius=IOS_METRICS["card_radius_compact"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["separator"],
        )
        group_panel.grid(row=0, column=0, sticky="nsew", padx=(8, 4), pady=8)

        ctk.CTkLabel(
            group_panel,
            text="그룹 목록",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(anchor="w", padx=10, pady=(10, 4))

        self._seq_group_listbox = tk.Listbox(
            group_panel,
            height=5,
            font=(IOS_FONTS["fallback"], 10),
            bg=COLORS["bg_log"],
            fg=COLORS["text_primary"],
            selectbackground=COLORS["accent"],
            selectforeground=COLORS["text_primary"],
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            activestyle="none",
            exportselection=False,
        )
        self._seq_group_listbox.pack(fill="x", padx=10, pady=(0, 6))

        group_repeat_frame = ctk.CTkFrame(group_panel, fg_color="transparent")
        group_repeat_frame.pack(fill="x", padx=10, pady=(0, 6))
        ctk.CTkLabel(
            group_repeat_frame,
            text="그룹 반복:",
            font=ctk.CTkFont(size=11),
            text_color=COLORS["text_secondary"],
        ).pack(side="left")
        self._seq_group_repeat_var = ctk.StringVar(value="1")
        self._seq_group_repeat_entry = ctk.CTkEntry(
            group_repeat_frame,
            textvariable=self._seq_group_repeat_var,
            width=56,
            height=26,
            fg_color=COLORS["bg_glass"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        self._seq_group_repeat_entry.pack(side="left", padx=(5, 5))
        ctk.CTkButton(
            group_repeat_frame,
            text="적용",
            command=self._seq_apply_group_repeat,
            width=48,
            height=26,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["pill_radius"],
        ).pack(side="left")

        group_btn_frame = ctk.CTkFrame(group_panel, fg_color="transparent")
        group_btn_frame.pack(fill="x", padx=10, pady=(0, 4))
        for btn_text, btn_cmd in [
            ("+ 그룹", self._seq_add_group),
            ("이름변경", self._seq_rename_group),
            ("삭제", self._seq_delete_group),
        ]:
            ctk.CTkButton(
                group_btn_frame,
                text=btn_text,
                command=btn_cmd,
                width=62,
                height=26,
                fg_color=COLORS["bg_glass"],
                hover_color=COLORS["bg_card_hover"],
                text_color=COLORS["text_primary"],
                font=ctk.CTkFont(size=10),
                corner_radius=IOS_METRICS["pill_radius"],
            ).pack(side="left", padx=(0, 4))

        ctk.CTkButton(
            group_panel,
            text="이 그룹을 자동실행으로 지정",
            command=self._seq_set_active_group,
            height=28,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11, weight="bold"),
            corner_radius=IOS_METRICS["pill_radius"],
        ).pack(fill="x", padx=10, pady=(0, 10))

        entry_panel = ctk.CTkFrame(
            seq_shell,
            fg_color=COLORS["bg_elevated"],
            corner_radius=IOS_METRICS["card_radius_compact"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["separator"],
        )
        entry_panel.grid(row=0, column=1, sticky="nsew", padx=(4, 8), pady=8)

        self._seq_group_title_label = ctk.CTkLabel(
            entry_panel,
            text="선택 그룹",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        self._seq_group_title_label.pack(anchor="w", padx=10, pady=(10, 4))

        seq_add_frame = ctk.CTkFrame(entry_panel, fg_color="transparent")
        seq_add_frame.pack(fill="x", padx=10, pady=(0, 6))

        seq_plan_names = ["목록 불러오는 중…"]
        self._seq_plan_add_var = ctk.StringVar(value=seq_plan_names[0] if seq_plan_names else "")
        self._seq_plan_add_dropdown = ctk.CTkComboBox(
            seq_add_frame,
            variable=self._seq_plan_add_var,
            values=seq_plan_names,
            width=200,
            height=28,
            fg_color=COLORS["bg_glass"],
            border_color=COLORS["border"],
            dropdown_fg_color=COLORS["bg_elevated"],
            dropdown_hover_color=COLORS["bg_card_hover"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        self._seq_plan_add_dropdown.pack(side="left")

        ctk.CTkButton(
            seq_add_frame,
            text="+ 추가",
            command=self._seq_add_plan,
            width=60,
            height=28,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["pill_radius"],
        ).pack(side="left", padx=(5, 0))

        seq_list_frame = ctk.CTkFrame(
            entry_panel,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["control_radius"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["separator"],
        )
        seq_list_frame.pack(fill="x", padx=10, pady=(0, 6))

        self._seq_listbox = tk.Listbox(
            seq_list_frame,
            height=6,
            font=(IOS_FONTS["fallback"], 11),
            bg=COLORS["bg_log"],
            fg=COLORS["text_primary"],
            selectbackground=COLORS["accent"],
            selectforeground=COLORS["text_primary"],
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            activestyle="none",
            exportselection=False,
        )
        self._seq_listbox.pack(fill="x", padx=5, pady=5)

        seq_btn_frame = ctk.CTkFrame(entry_panel, fg_color="transparent")
        seq_btn_frame.pack(fill="x", padx=10, pady=(0, 5))

        for btn_text, btn_cmd in [
            ("삭제", self._seq_remove_plan),
            ("▲ 위로", self._seq_move_up),
            ("▼ 아래로", self._seq_move_down),
        ]:
            ctk.CTkButton(
                seq_btn_frame,
                text=btn_text,
                command=btn_cmd,
                width=60,
                height=26,
                fg_color=COLORS["bg_glass"],
                hover_color=COLORS["bg_card_hover"],
                text_color=COLORS["text_primary"],
                font=ctk.CTkFont(size=11),
                corner_radius=IOS_METRICS["pill_radius"],
            ).pack(side="left", padx=(0, 5))

        # 반복횟수 수정 프레임
        seq_repeat_frame = ctk.CTkFrame(entry_panel, fg_color="transparent")
        seq_repeat_frame.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkLabel(
            seq_repeat_frame,
            text="반복횟수:",
            font=ctk.CTkFont(size=11),
            text_color=COLORS["text_secondary"],
        ).pack(side="left")

        self._seq_repeat_var = ctk.StringVar(value="1")
        self._seq_repeat_entry = ctk.CTkEntry(
            seq_repeat_frame,
            textvariable=self._seq_repeat_var,
            width=60,
            height=26,
            fg_color=COLORS["bg_glass"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        self._seq_repeat_entry.pack(side="left", padx=(5, 5))

        ctk.CTkButton(
            seq_repeat_frame,
            text="적용",
            command=self._seq_apply_repeat,
            width=50,
            height=26,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
            corner_radius=IOS_METRICS["pill_radius"],
        ).pack(side="left")

        self._seq_group_listbox.bind("<<ListboxSelect>>", self._seq_on_group_select)
        self._seq_listbox.bind("<<ListboxSelect>>", self._seq_on_select)

    def _seq_plan_name(self, plan_path: str) -> str:
        lookup = getattr(self, "_names_by_file", None)
        if lookup is not None:
            path = Path(plan_path)
            return lookup.get(path.name, path.stem)
        plan_name = Path(plan_path).stem
        for plan in getattr(self, "_auto_run_plan_list", []) or []:
            candidate = plan.get("path", "")
            if candidate == plan_path or Path(candidate).name == Path(plan_path).name:
                return plan.get("name", plan_name)
        return plan_name

    def _seq_write_groups_to_config(self, config) -> None:
        group_state = SimpleNamespace(
            plan_sequence_groups=getattr(self, "_seq_groups", []),
            active_plan_sequence_group_id=getattr(self, "_seq_active_group_id", ""),
            plan_sequence=[],
            plan_sequence_repeats=[],
        )
        config.player.plan_sequence_groups = normalize_plan_sequence_groups(group_state, mutate=True)
        config.player.active_plan_sequence_group_id = group_state.active_plan_sequence_group_id
        normalize_plan_sequence_groups(config.player, mutate=True)
        mirror_active_group_to_legacy(config.player)
        self._seq_groups = config.player.plan_sequence_groups
        self._seq_active_group_id = config.player.active_plan_sequence_group_id
        self._seq_sync_active_cache()

    def _seq_persist_groups_to_config(self) -> None:
        config = get_config()
        self._seq_write_groups_to_config(config)
        save_config()

    def _seq_selected_group(self) -> Optional[dict]:
        groups = getattr(self, "_seq_groups", []) or []
        if not groups:
            return None
        sel = self._seq_group_listbox.curselection() if hasattr(self, "_seq_group_listbox") else ()
        index = sel[0] if sel else getattr(self, "_seq_selected_group_index", 0)
        index = max(0, min(index, len(groups) - 1))
        self._seq_selected_group_index = index
        return groups[index]

    def _seq_current_entry_index(self, group: Optional[dict]) -> Optional[int]:
        entries = (group or {}).get("entries", []) or []
        if not entries:
            self._seq_selected_entry_index = 0
            return None
        sel = self._seq_listbox.curselection() if hasattr(self, "_seq_listbox") else ()
        index = sel[0] if sel else getattr(self, "_seq_selected_entry_index", 0)
        index = max(0, min(index, len(entries) - 1))
        self._seq_selected_entry_index = index
        return index

    def _seq_sync_active_cache(self) -> None:
        groups = getattr(self, "_seq_groups", []) or []
        active_id = getattr(self, "_seq_active_group_id", "") or (groups[0]["group_id"] if groups else "")
        active_group = next((g for g in groups if g.get("group_id") == active_id), groups[0] if groups else None)
        entries = list((active_group or {}).get("entries", []) or [])
        group_repeat = normalize_repeat_count((active_group or {}).get("repeat_count", 1))
        self._seq_plan_paths = []
        self._seq_plan_repeats = []
        for _ in range(group_repeat):
            for entry in entries:
                path = entry.get("plan_path", "")
                if not path:
                    continue
                self._seq_plan_paths.append(path)
                self._seq_plan_repeats.append(normalize_repeat_count(entry.get("repeat_count", 1)))

    def _seq_render_groups(self, select_index: Optional[int] = None) -> None:
        if not getattr(self, "_seq_groups", None):
            self._seq_groups = [make_plan_sequence_group()]
        if not getattr(self, "_seq_active_group_id", ""):
            self._seq_active_group_id = self._seq_groups[0]["group_id"]

        if select_index is None:
            select_index = getattr(self, "_seq_selected_group_index", 0)
        select_index = max(0, min(select_index, len(self._seq_groups) - 1))
        self._seq_selected_group_index = select_index

        self._seq_group_listbox.delete(0, tk.END)
        for group in self._seq_groups:
            marker = "●" if group.get("group_id") == self._seq_active_group_id else "○"
            entry_count = len(group.get("entries", []) or [])
            group_repeat = normalize_repeat_count(group.get("repeat_count", 1))
            self._seq_group_listbox.insert(
                tk.END,
                f"{marker} {truncate_ui_text(group.get('name', '그룹'), 26)}  ({entry_count}개 × {group_repeat}회)",
            )
        self._seq_group_listbox.selection_clear(0, tk.END)
        self._seq_group_listbox.selection_set(select_index)
        self._seq_group_listbox.activate(select_index)
        self._seq_render_entries()
        self._seq_sync_active_cache()

    def _seq_render_entries(self, select_index: Optional[int] = None) -> None:
        group = self._seq_selected_group()
        self._seq_listbox.delete(0, tk.END)
        if not group:
            self._seq_group_title_label.configure(text="선택 그룹 없음")
            return

        group_repeat = normalize_repeat_count(group.get("repeat_count", 1))
        active_badge = " · 자동실행" if group.get("group_id") == self._seq_active_group_id else ""
        self._seq_group_title_label.configure(
            text=f"{truncate_ui_text(group.get('name', '그룹'), 32)}{active_badge} · 그룹 {group_repeat}회"
        )
        if hasattr(self, "_seq_group_repeat_var"):
            self._seq_group_repeat_var.set(str(group_repeat))
        entries = group.get("entries", []) or []
        rows = []
        for index, entry in enumerate(entries, start=1):
            plan_path = entry.get("plan_path", "")
            repeat = normalize_repeat_count(entry.get("repeat_count", 1))
            rows.append(f"{index:02d}. {truncate_ui_text(self._seq_plan_name(plan_path), 34)}  ({repeat}회)")
        if rows:
            self._seq_listbox.insert(tk.END, *rows)

        if entries:
            if select_index is None:
                select_index = getattr(self, "_seq_selected_entry_index", 0)
            select_index = max(0, min(select_index, len(entries) - 1))
            self._seq_selected_entry_index = select_index
            self._seq_listbox.selection_clear(0, tk.END)
            self._seq_listbox.selection_set(select_index)
            self._seq_listbox.activate(select_index)
            self._seq_repeat_var.set(str(normalize_repeat_count(entries[select_index].get("repeat_count", 1))))
        else:
            self._seq_selected_entry_index = 0
            self._seq_repeat_var.set("1")

    def _seq_on_group_select(self, event=None) -> None:
        sel = self._seq_group_listbox.curselection()
        if sel:
            self._seq_selected_group_index = sel[0]
        self._seq_selected_entry_index = 0
        self._seq_render_entries()

    def _seq_apply_group_repeat(self) -> None:
        """선택 그룹 전체 반복횟수 변경"""
        group = self._seq_selected_group()
        if not group:
            return
        group_repeat = normalize_repeat_count(self._seq_group_repeat_var.get())
        group["repeat_count"] = group_repeat
        self._seq_persist_groups_to_config()
        self._seq_render_groups(self._seq_selected_group_index)
        logger.info(f"자동실행 그룹 반복횟수 저장: {group.get('name', '그룹')} → {group_repeat}회")

    def _seq_add_group(self) -> None:
        dialog = ctk.CTkInputDialog(text="새 그룹 이름을 입력하세요", title="자동실행 그룹 추가")
        name = (dialog.get_input() or "").strip()
        if not name:
            name = f"그룹 {len(getattr(self, '_seq_groups', []) or []) + 1}"
        self._seq_groups.append(make_plan_sequence_group(name))
        self._seq_persist_groups_to_config()
        self._seq_render_groups(len(self._seq_groups) - 1)

    def _seq_rename_group(self) -> None:
        group = self._seq_selected_group()
        if not group:
            return
        dialog = ctk.CTkInputDialog(
            text=f"그룹 이름을 입력하세요\n현재: {group.get('name', '그룹')}",
            title="그룹 이름 변경",
        )
        name = (dialog.get_input() or "").strip()
        if not name:
            return
        group["name"] = name
        self._seq_persist_groups_to_config()
        self._seq_render_groups(self._seq_selected_group_index)

    def _seq_delete_group(self) -> None:
        group = self._seq_selected_group()
        if not group:
            return
        if len(self._seq_groups) <= 1:
            group["entries"] = []
            self._seq_persist_groups_to_config()
            self._seq_render_groups(0)
            return
        self._seq_groups.pop(self._seq_selected_group_index)
        if group.get("group_id") == self._seq_active_group_id:
            self._seq_active_group_id = self._seq_groups[0]["group_id"]
        self._seq_persist_groups_to_config()
        self._seq_render_groups(max(0, self._seq_selected_group_index - 1))

    def _seq_set_active_group(self) -> None:
        group = self._seq_selected_group()
        if not group:
            return
        self._seq_active_group_id = group.get("group_id", "")
        self._seq_persist_groups_to_config()
        self._seq_render_groups(self._seq_selected_group_index)

    def _seq_add_plan(self) -> None:
        """선택 그룹에 플랜 추가"""
        group = self._seq_selected_group()
        if not group:
            return
        plan_name = self._seq_plan_add_var.get()
        if not plan_name or plan_name == "(플랜 없음)":
            return
        plan_path = ""
        for plan in self._auto_run_plan_list:
            if plan["name"] == plan_name:
                plan_path = plan["path"]
                break
        if not plan_path:
            return

        repeat_count = read_plan_repeat_count(plan_path, default=1)
        add_or_update_group_entry(group, plan_path, repeat_count)
        self._seq_persist_groups_to_config()
        self._seq_render_groups(self._seq_selected_group_index)

    def _seq_remove_plan(self) -> None:
        """선택 그룹에서 플랜 삭제"""
        group = self._seq_selected_group()
        idx = self._seq_current_entry_index(group)
        if not group or idx is None:
            return
        entries = group.get("entries", []) or []
        if idx < len(entries):
            entries.pop(idx)
            group["entries"] = entries
        self._seq_persist_groups_to_config()
        self._seq_render_groups(self._seq_selected_group_index)

    def _seq_move_up(self) -> None:
        """선택 그룹 내 플랜을 위로 이동"""
        group = self._seq_selected_group()
        idx = self._seq_current_entry_index(group)
        if not group or idx is None or idx == 0:
            return
        entries = group.get("entries", []) or []
        entries[idx - 1], entries[idx] = entries[idx], entries[idx - 1]
        group["entries"] = entries
        self._seq_persist_groups_to_config()
        self._seq_render_entries(idx - 1)

    def _seq_move_down(self) -> None:
        """선택 그룹 내 플랜을 아래로 이동"""
        group = self._seq_selected_group()
        idx = self._seq_current_entry_index(group)
        if not group or idx is None:
            return
        entries = group.get("entries", []) or []
        if idx >= len(entries) - 1:
            return
        entries[idx + 1], entries[idx] = entries[idx], entries[idx + 1]
        group["entries"] = entries
        self._seq_persist_groups_to_config()
        self._seq_render_entries(idx + 1)

    def _seq_on_select(self, event=None) -> None:
        """그룹 플랜 선택 시 반복횟수 표시"""
        group = self._seq_selected_group()
        idx = self._seq_current_entry_index(group)
        if not group or idx is None:
            return
        entries = group.get("entries", []) or []
        if idx < len(entries):
            self._seq_repeat_var.set(str(normalize_repeat_count(entries[idx].get("repeat_count", 1))))

    def _seq_apply_repeat(self) -> None:
        """선택 그룹 항목의 반복횟수 변경"""
        group = self._seq_selected_group()
        idx = self._seq_current_entry_index(group)
        if not group or idx is None:
            return
        entries = group.get("entries", []) or []
        if idx >= len(entries):
            return

        new_count = normalize_repeat_count(self._seq_repeat_var.get())
        entries[idx]["repeat_count"] = new_count
        plan_path = entries[idx].get("plan_path", "")

        try:
            if write_plan_repeat_count(plan_path, new_count):
                logger.info(f"그룹/플랜 반복횟수 저장: {Path(plan_path).stem} → {new_count}회")
        except Exception as e:
            logger.error(f"플랜 반복횟수 저장 실패: {e}")

        self._seq_persist_groups_to_config()
        self._seq_render_entries(idx)

    def _load_plan_list(self) -> list:
        """플랜 목록 로드"""
        import json
        from ..utils.config import DATA_DIR

        plans = []
        plans_dir = DATA_DIR / "plans"
        if plans_dir.exists():
            for plan_file in plans_dir.glob("*.json"):
                try:
                    data = load_json_file(plan_file)
                    plans.append({
                        "name": data.get("name", plan_file.stem),
                        "path": str(plan_file)
                    })
                except Exception:
                    pass
        return plans

    def _setup_appearance_settings(self, parent) -> None:
        """외관 설정 + 버튼 섹션"""
        card = self.create_card(parent, title=SETTINGS["appearance"])
        card.pack(fill="both", expand=True)

        # 스크롤 가능한 프레임
        scroll_frame = ctk.CTkScrollableFrame(
            card,
            fg_color="transparent",
            scrollbar_button_color=COLORS["border"],
            scrollbar_button_hover_color=COLORS["accent"],
        )
        scroll_frame.pack(fill="both", expand=True, padx=5, pady=5)

        # 설정 그리드
        grid_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        grid_frame.pack(fill="x", padx=10, pady=(0, 10))

        # 테마
        self._theme_var = ctk.StringVar()
        self._create_setting_row(
            grid_frame,
            SETTINGS["theme"],
            self._theme_var,
            [SETTINGS["theme_dark"], SETTINGS["theme_light"]],
            row=0,
            width=140,
        )

        # 언어
        self._language_var = ctk.StringVar()
        self._create_setting_row(
            grid_frame,
            SETTINGS["language"],
            self._language_var,
            ["한국어"],
            row=1,
            width=140,
        )

        # 구분선
        ctk.CTkFrame(scroll_frame, fg_color=COLORS["border"], height=1).pack(fill="x", padx=10, pady=10)

        # 진단 도구 섹션
        diag_label = ctk.CTkLabel(
            scroll_frame,
            text="진단 도구",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_secondary"],
        )
        diag_label.pack(anchor="w", padx=10)

        diag_frame = ctk.CTkFrame(scroll_frame, fg_color="transparent")
        diag_frame.pack(fill="x", padx=10, pady=(5, 10))

        # pyautogui 테스트 버튼
        self._test_btn = self.create_button(
            diag_frame,
            text="마우스 테스트",
            command=self._test_pyautogui,
            style="secondary",
            width=100,
            height=30,
        )
        self._test_btn.pack(side="left", padx=(0, 5))

        # 전체 기능 테스트 버튼
        self._full_test_btn = self.create_button(
            diag_frame,
            text="전체 테스트",
            command=self._run_full_test,
            style="primary",
            width=100,
            height=30,
        )
        self._full_test_btn.pack(side="left")

    def _setup_update_settings(self, parent) -> None:
        """업데이트 설정 섹션 (GitHub 기반)"""
        from ..utils.config import APP_VERSION

        card = ctk.CTkFrame(
            parent,
            fg_color=COLORS["bg_glass"],
            corner_radius=IOS_METRICS["card_radius"],
            border_width=IOS_METRICS["card_border_width"],
            border_color=COLORS["border"],
        )
        card.pack(fill="x", expand=False)

        content_frame = ctk.CTkFrame(card, fg_color="transparent")
        content_frame.pack(fill="x", padx=14, pady=8)

        # 1행: 버전 + 저장소
        row1 = ctk.CTkFrame(content_frame, fg_color="transparent")
        row1.pack(fill="x", pady=(0, 6))

        ctk.CTkLabel(
            row1,
            text="업데이트 설정",
            font=ctk.CTkFont(family=IOS_FONTS["family"], size=13, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left", padx=(0, 10))

        # 버전 표시
        self._version_frame = ctk.CTkFrame(
            row1,
            fg_color=COLORS["accent"],
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        self._version_frame.pack(side="left", padx=(0, 10))

        self._current_version_label = ctk.CTkLabel(
            self._version_frame,
            text=f"v{APP_VERSION}",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=COLORS["text_primary"],
        )
        self._current_version_label.pack(padx=10, pady=4)

        # 최신 버전 여부 플래그
        self._is_latest_version = False

        # GitHub 저장소 입력
        ctk.CTkLabel(
            row1,
            text="저장소:",
            font=ctk.CTkFont(size=11),
            text_color=COLORS["text_secondary"],
        ).pack(side="left", padx=(0, 5))

        config = get_config()
        self._github_repo_var = ctk.StringVar(value=getattr(config.update, "github_repo", ""))
        self._github_repo_entry = ctk.CTkEntry(
            row1,
            textvariable=self._github_repo_var,
            placeholder_text="username/repo",
            width=210,
            height=28,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=11),
        )
        self._github_repo_entry.pack(side="left", fill="x", expand=True)

        # 자동 업데이트 체크박스
        self._auto_update_var = ctk.BooleanVar(value=bool(getattr(config.update, "auto_check", False)))
        self._auto_update_checkbox = ctk.CTkCheckBox(
            row1,
            text="자동 업데이트 확인",
            variable=self._auto_update_var,
            command=self._toggle_auto_update,
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=COLORS["text_primary"],
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
        )
        self._auto_update_checkbox.pack(side="left", padx=(12, 0))

        # 2행: 버튼들
        row2 = ctk.CTkFrame(content_frame, fg_color="transparent")
        row2.pack(fill="x")

        # 버전 확인 버튼
        self._check_update_btn = ctk.CTkButton(
            row2,
            text="🔍 버전 확인",
            command=self._check_for_updates,
            width=110,
            height=30,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._check_update_btn.pack(side="left", padx=(0, 8))

        # 업데이트 다운로드 버튼
        self._do_update_btn = ctk.CTkButton(
            row2,
            text="⬇️ 업데이트",
            command=self._perform_update,
            width=110,
            height=30,
            fg_color=COLORS["success"],
            hover_color=COLORS["green_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._do_update_btn.pack(side="left", padx=(0, 8))

        # 상태 표시
        row3 = ctk.CTkFrame(
            row2,
            fg_color=COLORS["bg_dark"],
            corner_radius=IOS_METRICS["control_radius_small"],
        )
        row3.pack(side="left", fill="x", expand=True)

        self._update_status_icon = ctk.CTkLabel(
            row3,
            text="ℹ️",
            font=ctk.CTkFont(size=11),
        )
        self._update_status_icon.pack(side="left", padx=(8, 4), pady=4)

        self._update_status_label = ctk.CTkLabel(
            row3,
            text="저장소를 입력하세요",
            font=ctk.CTkFont(size=11),
            text_color=COLORS["text_muted"],
        )
        self._update_status_label.pack(side="left", padx=(0, 8), pady=4)

        # 마지막 업데이트 시간 (우측)
        self._last_update_label = ctk.CTkLabel(
            row3,
            text="",
            font=ctk.CTkFont(size=10),
            text_color=COLORS["text_muted"],
        )
        self._last_update_label.pack(side="right", padx=8, pady=4)

        # 릴리즈 데이터 초기화
        self._latest_release = None

    def _setup_save_button(self, parent) -> None:
        """하단 저장 버튼 (모든 설정 저장)"""
        # 버튼 컨테이너
        btn_container = ctk.CTkFrame(parent, fg_color="transparent")
        btn_container.pack(fill="x", pady=5)

        # 왼쪽: 초기화 버튼
        self._reset_btn = ctk.CTkButton(
            btn_container,
            text="🔄 설정 초기화",
            command=self._reset_settings,
            width=120,
            height=45,
            fg_color=COLORS["warning"],
            hover_color=COLORS["confidence_amber_hover"],
            text_color=COLORS["bg_content"],
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self._reset_btn.pack(side="left", padx=(0, 10))

        # 오른쪽: 저장 버튼
        self._save_all_btn = ctk.CTkButton(
            btn_container,
            text="💾 설정 저장",
            command=self._save_all_settings,
            width=150,
            height=45,
            fg_color=COLORS["success"],
            hover_color=COLORS["green_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self._save_all_btn.pack(side="left")

    def _save_all_settings(self) -> None:
        """현재 노출된 설정 저장"""
        from tkinter import messagebox

        try:
            if not self._save_settings():
                return

            messagebox.showinfo("저장 완료", "설정이 저장되었습니다!")
            logger.info("모든 설정 저장 완료")

        except Exception as e:
            logger.error(f"설정 저장 오류: {e}", exc_info=True)
            messagebox.showerror("오류", f"설정 저장 중 오류가 발생했습니다:\n{e}")

    def _toggle_auto_update(self) -> None:
        """자동 업데이트 확인 설정 토글"""
        config = get_config()
        config.update.auto_check = self._auto_update_var.get()
        save_config()
        logger.info(f"자동 업데이트 확인: {config.update.auto_check}")

    def _save_github_repo(self) -> None:
        """GitHub 저장소 저장"""
        from tkinter import messagebox

        repo = self._github_repo_var.get().strip()

        if not repo:
            messagebox.showwarning("경고", "GitHub 저장소를 입력하세요.")
            return

        # 형식 검증 (username/repo)
        if "/" not in repo or repo.count("/") != 1:
            messagebox.showwarning(
                "형식 오류",
                "저장소 형식이 올바르지 않습니다.\n\n"
                "올바른 형식: username/repository\n"
                "예: myname/wincro"
            )
            return

        # 설정에 저장
        config = get_config()
        config.update.github_repo = repo
        save_config()

        # UI 업데이트
        self._update_status_icon.configure(text="✅")
        self._update_status_label.configure(
            text="저장소가 저장되었습니다",
            text_color=COLORS["success_text"]
        )

        messagebox.showinfo("저장 완료", f"GitHub 저장소가 저장되었습니다.\n\n{repo}")
        logger.info(f"GitHub 저장소 저장: {repo}")

    def _check_for_updates(self) -> None:
        """GitHub에서 새 버전 확인"""
        import threading

        repo = self._github_repo_var.get().strip()
        if not repo:
            from tkinter import messagebox
            messagebox.showwarning("경고", "GitHub 저장소를 먼저 입력하세요.")
            return

        # 버튼 비활성화
        self._check_update_btn.configure(state="disabled", text="확인 중...")
        self._update_status_icon.configure(text="⏳")
        self._update_status_label.configure(text="버전 확인 중...", text_color=COLORS["warning_text"])

        thread = threading.Thread(target=self._check_version_thread, args=(repo,), daemon=True)
        self._active_threads = [t for t in self._active_threads if t.is_alive()]
        self._active_threads.append(thread)
        thread.start()

    def _check_version_thread(self, repo: str) -> None:
        """인증서 검증을 유지한 상태로 최신 버전을 확인한다."""
        from ..utils.config import APP_VERSION
        from ..utils.updater import check_for_update
        import urllib.error
        import socket

        try:
            # 캐싱된 업데이트 체크 사용 (API 제한 방지)
            result = check_for_update(repo, APP_VERSION)
            if result:
                if result.get("cached"):
                    logger.info("캐시된 업데이트 정보 사용")
                if result.get("update_available"):
                    ver = result["version"]
                    rel_data = result.get("release_data")
                    self._post_ui(lambda v=ver, d=rel_data: self._show_update_available(v, d))
                else:
                    ver = APP_VERSION
                    self._post_ui(lambda v=ver: self._show_up_to_date(v))
                return

            # check_for_update가 결과를 만들지 못하면 동일한 보안 연결로 한 번만
            # 직접 조회한다. 인증서 검증을 끄는 폴백은 업데이트 변조 위험이 있다.
            data = self._fetch_latest_release_direct(repo)
            last_error = None if data else RuntimeError("보안 연결로 릴리즈 정보를 가져오지 못했습니다")

            # 결과 처리
            if data:
                try:
                    latest_version = data.get("tag_name", "").lstrip("v")
                    current_version = APP_VERSION
                    logger.info(f"버전 비교: 최신={latest_version}, 현재={current_version}")

                    if self._compare_versions(latest_version, current_version) > 0:
                        ver = latest_version
                        rel_data = data
                        self._post_ui(lambda v=ver, d=rel_data: self._show_update_available(v, d))
                    else:
                        ver = current_version
                        self._post_ui(lambda v=ver: self._show_up_to_date(v))
                except Exception as e:
                    logger.error(f"버전 비교 오류: {e}")
                    self._post_ui(lambda: self._update_check_failed("버전 정보 파싱 실패"))
            else:
                # 모든 방법 실패 - 사용자 친화적 메시지
                error_detail = "연결 실패"
                if last_error:
                    error_str = str(last_error)
                    reason_str = str(getattr(last_error, 'reason', ''))

                    if isinstance(last_error, urllib.error.HTTPError):
                        if last_error.code == 404:
                            error_detail = "저장소를 찾을 수 없음"
                        elif last_error.code == 403:
                            error_detail = "API 제한 - 잠시 후 재시도"
                        else:
                            error_detail = f"HTTP {last_error.code}"
                    elif isinstance(last_error, urllib.error.URLError):
                        if "SSL" in reason_str or "CERTIFICATE" in reason_str.upper():
                            error_detail = "SSL 오류 - VPN/방화벽 확인"
                        elif "Connection refused" in reason_str:
                            error_detail = "연결 거부됨"
                        elif "Name or service not known" in reason_str:
                            error_detail = "인터넷 연결 확인"
                        elif "timed out" in reason_str.lower():
                            error_detail = "시간 초과"
                        else:
                            error_detail = reason_str[:20] if reason_str else "연결 오류"
                    elif isinstance(last_error, socket.timeout):
                        error_detail = "시간 초과"
                    elif "SSL" in error_str or "CERTIFICATE" in error_str.upper():
                        error_detail = "SSL 오류"
                    else:
                        error_detail = error_str[:20]

                logger.error(f"모든 연결 방법 실패: {last_error}")
                self._post_ui(lambda e=error_detail: self._update_check_failed(e))

        except Exception as e:
            # 전체 스레드 예외 발생 시 UI 복구
            logger.error(f"버전 확인 스레드 예외: {e}", exc_info=True)
            self._post_ui(lambda: self._update_check_failed("예기치 않은 오류"))

    def _compare_versions(self, v1: str, v2: str) -> int:
        """버전 비교 (v1 > v2: 1, v1 == v2: 0, v1 < v2: -1)"""
        try:
            parts1 = [int(x) for x in v1.split(".")]
            parts2 = [int(x) for x in v2.split(".")]

            # 길이 맞추기
            while len(parts1) < len(parts2):
                parts1.append(0)
            while len(parts2) < len(parts1):
                parts2.append(0)

            for p1, p2 in zip(parts1, parts2):
                if p1 > p2:
                    return 1
                elif p1 < p2:
                    return -1
            return 0
        except (ValueError, AttributeError):
            return 0

    def _show_update_available(self, new_version: str, release_data: dict) -> None:
        """새 버전 사용 가능 표시"""
        try:
            from ..utils.config import APP_VERSION
            logger.info(f"새 버전 발견: {new_version} (현재: {APP_VERSION})")

            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            self._update_status_icon.configure(text="🆕")
            self._update_status_label.configure(
                text=f"새 버전: v{new_version} (현재: v{APP_VERSION})",
                text_color=COLORS["warning_text"]
            )
            # 상단 버전 라벨도 업데이트
            self._current_version_label.configure(text=f"🆕 v{APP_VERSION}→v{new_version}")
            # 버전 프레임 색상 변경 (안전하게)
            if hasattr(self, '_version_frame'):
                self._version_frame.configure(fg_color=COLORS["warning"])

            # 릴리즈 데이터 저장 (다운로드용)
            self._latest_release = release_data
            self._is_latest_version = False

            # 버전 저장
            config = get_config()
            config.update.last_version = new_version
            save_config()
        except Exception as e:
            logger.error(f"_show_update_available 오류: {e}", exc_info=True)

    def _show_up_to_date(self, current_version: str) -> None:
        """최신 버전 표시"""
        try:
            logger.info(f"최신 버전 확인됨: {current_version}")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            self._update_status_icon.configure(text="✅")
            self._update_status_label.configure(
                text=f"최신 버전입니다! (v{current_version})",
                text_color=COLORS["success_text"]
            )
            # 상단 버전 라벨도 업데이트
            self._current_version_label.configure(text=f"✅ v{current_version}")
            # 버전 프레임 색상 변경 (안전하게)
            if hasattr(self, '_version_frame'):
                self._version_frame.configure(fg_color=COLORS["success"])
            self._latest_release = None
            self._is_latest_version = True
        except Exception as e:
            logger.error(f"_show_up_to_date 오류: {e}", exc_info=True)

    def _update_check_failed(self, message: str) -> None:
        """버전 확인 실패"""
        try:
            logger.warning(f"버전 확인 실패: {message}")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            self._update_status_icon.configure(text="❌")
            self._update_status_label.configure(
                text=f"확인 실패: {message}",
                text_color=COLORS["error"]
            )
        except Exception as e:
            logger.error(f"_update_check_failed 오류: {e}", exc_info=True)

    def _fetch_latest_release_direct(self, repo: str) -> dict:
        """인증서가 검증된 HTTPS 연결로 릴리즈 정보를 직접 가져온다."""
        import json
        from ..utils.update_service import ssl_fallback_connect

        try:
            api_url = f"https://api.github.com/repos/{repo}/releases/latest"
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept': 'application/vnd.github.v3+json'
            }

            with ssl_fallback_connect(api_url, headers=headers, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as e:
            logger.error(f"릴리즈 정보 가져오기 전체 오류: {e}")
            return None

    def _perform_update(self) -> None:
        """GitHub에서 업데이트 수행 - 버전 확인 없이도 가능"""
        from tkinter import messagebox
        from ..utils.config import APP_VERSION
        import threading

        repo = self._github_repo_var.get().strip()
        if not repo:
            messagebox.showwarning("경고", "GitHub 저장소를 먼저 입력하세요.")
            return

        # 최신 버전 체크 (버전 확인이 성공한 경우)
        if hasattr(self, '_is_latest_version') and self._is_latest_version:
            messagebox.showinfo("안내", "이미 최신 버전입니다!")
            return

        # 릴리즈 정보가 있으면 바로 사용
        if hasattr(self, '_latest_release') and self._latest_release:
            release = self._latest_release
            version = release.get("tag_name", "").lstrip("v")
        else:
            # 릴리즈 정보가 없으면 - 현재 버전 보여주고 물어봄
            if not messagebox.askyesno(
                "업데이트",
                f"현재 버전: v{APP_VERSION}\n\n"
                f"버전 확인을 하지 않았거나 실패했습니다.\n"
                f"최신 릴리즈를 직접 다운로드하시겠습니까?\n\n"
                f"(네트워크 문제로 버전 확인이 안 될 때 사용)"
            ):
                return

            # 직접 릴리즈 정보 가져오기 시도
            self._do_update_btn.configure(state="disabled", text="확인 중...")
            self._check_update_btn.configure(state="disabled")
            self._update_status_label.configure(text="릴리즈 정보 가져오는 중...", text_color=COLORS["warning_text"])
            self.update()

            release = self._fetch_latest_release_direct(repo)
            if not release:
                self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
                self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
                messagebox.showerror("오류", "릴리즈 정보를 가져올 수 없습니다.\n\n네트워크 연결을 확인해주세요.")
                return

            version = release.get("tag_name", "").lstrip("v")

        # 다운로드할 에셋 찾기 (zip 파일만 지원)
        assets = release.get("assets", [])
        zip_asset = None

        for asset in assets:
            name = asset.get("name", "").lower()
            if name.endswith(".zip"):
                zip_asset = asset
                break

        if not zip_asset:
            self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            messagebox.showerror("오류", "다운로드 가능한 zip 파일이 없습니다.\n\nGitHub Release에 zip 파일을 첨부해주세요.")
            return

        from ..utils.update_service import find_checksum_asset

        checksum_asset = find_checksum_asset(release, zip_asset)
        if not zip_asset.get("digest") and not checksum_asset:
            self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            messagebox.showerror(
                "오류",
                "업데이트 무결성 파일(.sha256)이 없습니다.\n안전하지 않은 업데이트는 설치하지 않습니다.",
            )
            return

        # 다운로드 URL 검증
        download_url = zip_asset.get("browser_download_url")
        if not download_url:
            self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            messagebox.showerror("오류", "다운로드 URL을 찾을 수 없습니다.")
            return

        # 확인 메시지
        asset_to_download = zip_asset
        file_name = asset_to_download.get("name", "unknown")
        file_size = asset_to_download.get("size", 0) / (1024 * 1024)

        if not messagebox.askyesno(
            "업데이트 확인",
            f"새 버전을 다운로드합니다.\n\n"
            f"현재 버전: v{APP_VERSION}\n"
            f"새 버전: v{version}\n"
            f"파일: {file_name}\n"
            f"크기: {file_size:.1f} MB\n\n"
            f"다운로드 후 프로그램이 재시작됩니다.\n"
            f"계속하시겠습니까?"
        ):
            self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
            self._check_update_btn.configure(state="normal", text="🔍 버전 확인")
            return

        # 버튼 비활성화
        self._do_update_btn.configure(state="disabled", text="다운로드 중...")
        self._check_update_btn.configure(state="disabled")

        self._update_status_icon.configure(text="⏳")
        self._update_status_label.configure(text="다운로드 중...", text_color=COLORS["warning_text"])

        # 다운로드 스레드 시작
        thread = threading.Thread(
            target=self._download_update_thread,
            args=(asset_to_download, checksum_asset, version),
            daemon=True
        )
        thread.start()

    def _download_update_thread(self, asset: dict, checksum_asset: dict | None, version: str) -> None:
        """업데이트 다운로드 스레드 (인증서 및 SHA-256 검증)."""
        import os
        import sys
        from ..utils.update_service import (
            ssl_fallback_connect, download_file,
            extract_and_find_exe, save_update_config,
            get_update_paths, classify_error, build_shortcut_icon_refresh_batch,
            fetch_expected_sha256, verify_file_sha256,
        )

        try:
            download_url = asset.get("browser_download_url")
            file_name = asset.get("name", "update.zip")

            if not download_url:
                self._post_ui(lambda: self._update_failed("다운로드 URL이 없습니다"))
                return

            if not file_name.endswith(".zip"):
                file_name = f"{file_name}.zip"

            logger.info(f"다운로드 시작: {download_url}")
            self._post_ui(lambda: self._update_status_label.configure(text="연결 중..."))

            paths = get_update_paths()
            temp_path = os.path.join(paths["temp_dir"], file_name)
            logger.info(f"다운로드 경로: {temp_path}")
            expected_sha256 = fetch_expected_sha256(asset, checksum_asset)

            # SSL 다중 폴백 방식으로 연결 시도
            try:
                response = ssl_fallback_connect(
                    download_url,
                    on_status=lambda msg: self._post_ui(lambda m=msg:
                        self._update_status_label.configure(text=m)),
                )
            except ConnectionError as e:
                self._post_ui(lambda msg=str(e): self._update_failed(msg))
                return

            with response:
                total_size = int(response.headers.get('Content-Length', 0))
                logger.info(f"파일 크기: {total_size / (1024*1024):.1f} MB")
                last_ui_percent = -1

                def _on_progress(downloaded, total):
                    nonlocal last_ui_percent
                    if total > 0:
                        percent = int(downloaded / total * 100)
                        if percent >= last_ui_percent + 5 or percent == 100:
                            last_ui_percent = percent
                            mb_down = downloaded / (1024 * 1024)
                            mb_total = total / (1024 * 1024)
                            self._post_ui(lambda p=percent, d=mb_down, t=mb_total:
                                self._update_status_label.configure(
                                    text=f"다운로드 중... {p}% ({d:.1f}/{t:.1f}MB)"
                                ))

                self._post_ui(lambda t=total_size: self._update_status_label.configure(
                    text=f"다운로드 중... 0% (0/{t/(1024*1024):.1f}MB)"
                ))

                download_file(response, temp_path, chunk_size=131072, on_progress=_on_progress)

            self._post_ui(lambda: self._update_status_label.configure(text="무결성 확인 중..."))
            verify_file_sha256(temp_path, expected_sha256)

            self._post_ui(lambda: self._update_status_label.configure(text="압축 해제 중..."))

            # 개발 모드 체크
            if not getattr(sys, 'frozen', False):
                self._post_ui(lambda: self._update_success_dev(version, temp_path))
                return

            # 압축 해제 및 exe 찾기
            try:
                new_app_dir, new_exe_name = extract_and_find_exe(temp_path, paths["extract_dir"])
            except FileNotFoundError:
                self._post_ui(lambda: self._update_failed("업데이트 파일에 exe가 없습니다"))
                return

            logger.info(f"새 앱 디렉토리: {new_app_dir}, 새 exe: {new_exe_name}")
            self._post_ui(lambda: self._update_status_label.configure(text="업데이트 준비 중..."))

            # 배치 파일 생성 (전체 폴더 교체)
            current_exe = paths["current_exe"]
            app_dir = paths["app_dir"]
            exe_name = paths["exe_name"]
            temp_dir = paths["temp_dir"]
            extract_dir = paths["extract_dir"]
            batch_path = paths["batch_path"]
            data_dir = paths["data_dir"]
            data_backup = paths["data_backup"]
            shortcut_refresh_batch = build_shortcut_icon_refresh_batch(app_dir)

            batch_content = f'''@echo off
chcp 65001 >nul
echo.
echo ========================================
echo   업무지원도구 업데이트 v{version}
echo ========================================
echo.

echo [1/6] 프로그램 강제 종료 중...
taskkill /f /im "{exe_name}" >nul 2>&1
timeout /t 2 /nobreak >nul

echo [2/6] 사용자 데이터 백업 중...
if exist "{data_dir}" (
    xcopy /E /I /Y /Q "{data_dir}" "{data_backup}" >nul 2>&1
)

echo [3/6] 기존 파일 삭제 중...
rd /s /q "{app_dir}\\_internal" 2>nul
del /q "{current_exe}" 2>nul

echo [4/6] 새 파일 복사 중...
xcopy /E /I /Y /Q "{new_app_dir}\\*" "{app_dir}\\" >nul 2>&1
if errorlevel 1 (
    echo.
    echo [오류] 파일 복사 실패!
    pause
    exit /b 1
)
set "NEW_EXE_NAME="
set "NEW_EXE_NAME={new_exe_name}"
if not defined NEW_EXE_NAME (
    echo.
    echo [오류] 새 exe 파일이 없습니다: {new_exe_name}
    pause
    exit /b 1
)
if not exist "{app_dir}\\%NEW_EXE_NAME%" (
    echo.
    echo [오류] 허용된 새 exe 파일이 없습니다: %NEW_EXE_NAME%
    pause
    exit /b 1
)

echo [5/6] 설정 파일 복원 중...
if exist "{data_backup}\\업무지원도구.db" (
    copy /y "{data_backup}\\업무지원도구.db" "{app_dir}\\_internal\\data\\업무지원도구.db" >nul 2>&1
)
if exist "{data_backup}\\작업도우미.db" (
    copy /y "{data_backup}\\작업도우미.db" "{app_dir}\\_internal\\data\\작업도우미.db" >nul 2>&1
)
if exist "{data_backup}\\wincro.db" (
    copy /y "{data_backup}\\wincro.db" "{app_dir}\\_internal\\data\\wincro.db" >nul 2>&1
)
if exist "{data_backup}\\window_positions.json" (
    copy /y "{data_backup}\\window_positions.json" "{app_dir}\\_internal\\data\\window_positions.json" >nul 2>&1
)
if exist "{data_backup}\\.keyfile" (
    copy /y "{data_backup}\\.keyfile" "{app_dir}\\_internal\\data\\.keyfile" >nul 2>&1
)
if exist "{data_backup}\\config.json" (
    copy /y "{data_backup}\\config.json" "{app_dir}\\_internal\\data\\config.json" >nul 2>&1
)
if exist "{data_backup}\\game_mode_defaults.json" (
    copy /y "{data_backup}\\game_mode_defaults.json" "{app_dir}\\_internal\\data\\game_mode_defaults.json" >nul 2>&1
)
if exist "{data_backup}\\waypoint_presets.json" (
    copy /y "{data_backup}\\waypoint_presets.json" "{app_dir}\\_internal\\data\\waypoint_presets.json" >nul 2>&1
)

echo [6/6] 사용자 데이터 병합 중...
if exist "{data_backup}\\recordings" (
    xcopy /E /I /Y /Q "{data_backup}\\recordings\\*" "{app_dir}\\_internal\\data\\recordings\\" >nul 2>&1
)
REM plans 폴더는 새 버전 파일로 덮어씀 (백업 안함)
if exist "{data_backup}\\sequences" (
    xcopy /E /I /Y /Q "{data_backup}\\sequences\\*" "{app_dir}\\_internal\\data\\sequences\\" >nul 2>&1
)
if exist "{data_backup}\\templates" (
    xcopy /E /I /Y /Q "{data_backup}\\templates\\*" "{app_dir}\\_internal\\data\\templates\\" >nul 2>&1
)
if exist "{data_backup}\\triggers" (
    xcopy /E /I /Y /Q "{data_backup}\\triggers\\*" "{app_dir}\\_internal\\data\\triggers\\" >nul 2>&1
)
{shortcut_refresh_batch}
rd /s /q "{data_backup}" 2>nul

echo.
echo ========================================
echo   업데이트 완료! 재시작 중...
echo ========================================
timeout /t 2 /nobreak >nul

start "" "{app_dir}\\%NEW_EXE_NAME%"

rd /s /q "{extract_dir}" 2>nul
del /q "{temp_path}" 2>nul
del "%~f0"
'''

            with open(batch_path, 'w', encoding='utf-8-sig') as f:
                f.write(batch_content)

            # 마지막 업데이트 시간 저장
            save_update_config(version)

            # 배치 파일 실행하고 프로그램 종료
            self._post_ui(lambda: self._start_update_and_exit(batch_path))

        except Exception as e:
            error_msg = classify_error(e)
            logger.error(f"업데이트 다운로드 오류: {e}", exc_info=True)
            self._post_ui(lambda msg=error_msg: self._update_failed(msg))

    def _start_update_and_exit(self, batch_path: str) -> None:
        """배치 파일 실행 후 종료"""
        import subprocess
        import os

        from tkinter import messagebox

        # 배치 파일 존재 확인
        if not os.path.exists(batch_path):
            messagebox.showerror("업데이트 오류", "업데이트 스크립트를 찾을 수 없습니다.")
            self._update_failed("배치 파일 생성 실패")
            return

        # The updater replaces the running tree. Do not hand it off until all
        # user settings have been durably written and reloaded from disk.
        if not save_config():
            logger.error("manual update cancelled because config persistence failed")
            messagebox.showerror(
                "업데이트 오류",
                "설정 저장을 확인하지 못해 업데이트를 중단했습니다.\n"
                "저장 공간과 파일 권한을 확인한 뒤 다시 시도하세요.",
            )
            return

        messagebox.showinfo(
            "업데이트",
            "업데이트를 적용하기 위해 프로그램을 종료합니다.\n"
            "업데이트 창이 열리면 자동으로 진행됩니다.\n\n"
            "⚠️ 업데이트 창을 닫지 마세요!"
        )

        logger.info(f"배치 파일 실행: {batch_path}")

        # 배치 파일 실행 (새 창에서 보이도록)
        try:
            from .main_window import _release_runtime_input_for_shutdown
            if not _release_runtime_input_for_shutdown():
                raise RuntimeError("input state cleanup failed before update handoff")
        except Exception as e:
            try:
                from ..utils.input_controller import unblock_automation_input
                unblock_automation_input()
            except Exception:
                pass
            logger.error(f"manual update input cleanup failed; update cancelled: {e}")
            messagebox.showerror(
                "업데이트 오류",
                "키보드/마우스 안전 해제에 실패하여 업데이트를 중단했습니다.\n"
                "프로그램을 다시 시작한 뒤 재시도하세요.",
            )
            return

        try:
            subprocess.Popen(
                ['cmd', '/c', 'start', 'cmd', '/c', batch_path],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        except Exception as e:
            try:
                from ..utils.input_controller import unblock_automation_input
                unblock_automation_input()
            except Exception:
                pass
            logger.error(f"배치 파일 실행 실패: {e}")
            messagebox.showerror("업데이트 오류", f"업데이트 스크립트 실행 실패:\n{e}")
            return

        # Config was already durably saved above. Avoid routing through
        # ``_on_close`` because that would save a second time after the updater
        # has started and could leave the updater waiting if that retry failed.
        toplevel = None
        try:
            toplevel = self.winfo_toplevel()
            cleanup = getattr(toplevel, "cleanup_resources", None)
            if callable(cleanup):
                cleanup()
        except Exception as exc:
            logger.error(f"업데이트 인계 후 리소스 정리 실패: {exc}", exc_info=True)
        try:
            from ..app import _shutdown_thread_pool

            _shutdown_thread_pool()
        except Exception as exc:
            logger.error(f"업데이트 인계 후 스레드풀 정리 실패: {exc}", exc_info=True)
        try:
            if toplevel is not None:
                toplevel.destroy()
        except Exception as exc:
            logger.error(f"업데이트 인계 후 창 종료 실패: {exc}")
        try:
            from ..utils.logger import shutdown_logging

            logger.info("수동 업데이트 프로세스로 제어권 이전 완료")
            shutdown_logging()
        finally:
            # All owned resources and queued logs have been drained. The
            # detached updater must see this process disappear immediately.
            os._exit(0)

    def _update_success_dev(self, version: str, file_path: str) -> None:
        """개발 모드 업데이트 성공 (테스트용)"""
        from tkinter import messagebox

        self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
        self._check_update_btn.configure(state="normal", text="🔍 버전 확인")

        self._update_status_icon.configure(text="✅")
        self._update_status_label.configure(
            text=f"다운로드 완료 (개발 모드)",
            text_color=COLORS["success_text"]
        )

        messagebox.showinfo(
            "다운로드 완료 (개발 모드)",
            f"새 버전 v{version} 다운로드 완료!\n\n"
            f"파일 위치: {file_path}\n\n"
            f"(개발 모드에서는 자동 업데이트가 적용되지 않습니다)"
        )

    def _update_success(self) -> None:
        """업데이트 성공 처리"""
        from tkinter import messagebox

        # UI 복구
        self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
        self._check_update_btn.configure(state="normal", text="🔍 버전 확인")

        # 상태 업데이트
        self._update_status_icon.configure(text="✅")
        self._update_status_label.configure(
            text="업데이트 완료!",
            text_color=COLORS["success_text"]
        )

        # 마지막 업데이트 시간 표시
        config = get_config()
        if config.update.last_update:
            self._last_update_label.configure(text=f"마지막 업데이트: {config.update.last_update}")

        messagebox.showinfo(
            "업데이트 완료",
            "업데이트가 성공적으로 완료되었습니다!"
        )
        logger.info("업데이트 완료")

    def _update_failed(self, message: str) -> None:
        """업데이트 실패 처리"""
        from tkinter import messagebox

        # UI 복구
        self._do_update_btn.configure(state="normal", text="⬇️ 업데이트")
        self._check_update_btn.configure(state="normal", text="🔍 버전 확인")

        # 상태 업데이트
        self._update_status_icon.configure(text="❌")
        self._update_status_label.configure(
            text=f"업데이트 실패: {message[:50]}",
            text_color=COLORS["error"]
        )

        messagebox.showerror("업데이트 실패", f"업데이트에 실패했습니다.\n\n{message}")
        logger.error(f"업데이트 실패: {message}")

    def _create_checkbox(
        self, parent, text: str, variable: ctk.BooleanVar
    ) -> ctk.CTkCheckBox:
        """체크박스 생성"""
        checkbox = ctk.CTkCheckBox(
            parent,
            text=text,
            variable=variable,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        checkbox.pack(anchor="w", pady=6)
        return checkbox

    def _create_setting_row(
        self,
        parent,
        label: str,
        variable: ctk.StringVar,
        values: list,
        row: int,
        width: int = 120,
    ) -> None:
        """설정 행 생성 (ComboBox)"""
        self.create_label(parent, text=label, style="caption").grid(
            row=row, column=0, padx=(0, 15), pady=8, sticky="w"
        )

        combo = ctk.CTkComboBox(
            parent,
            values=values,
            variable=variable,
            width=width,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            dropdown_fg_color=COLORS["bg_card"],
            dropdown_hover_color=COLORS["bg_dark"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        combo.grid(row=row, column=1, pady=8, sticky="w")

    def _create_entry_row(
        self, parent, label: str, variable: ctk.StringVar, row: int, width: int = 120
    ) -> None:
        """설정 행 생성 (Entry)"""
        self.create_label(parent, text=label, style="caption").grid(
            row=row, column=0, padx=(0, 15), pady=8, sticky="w"
        )

        entry = ctk.CTkEntry(
            parent,
            textvariable=variable,
            width=width,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        entry.grid(row=row, column=1, pady=8, sticky="w")

    def _create_setting_row_with_help(
        self,
        parent,
        label: str,
        variable: ctk.StringVar,
        values: list,
        row: int,
        help_text: str = "",
        width: int = 120,
    ) -> None:
        """설정 행 생성 (ComboBox + 도움말)"""
        # 레이블 프레임
        label_frame = ctk.CTkFrame(parent, fg_color="transparent")
        label_frame.grid(row=row, column=0, padx=(0, 15), pady=8, sticky="w")

        self.create_label(label_frame, text=label, style="caption").pack(anchor="w")
        if help_text:
            ctk.CTkLabel(
                label_frame,
                text=help_text,
                font=ctk.CTkFont(size=10),
                text_color=COLORS["text_muted"],
            ).pack(anchor="w")

        combo = ctk.CTkComboBox(
            parent,
            values=values,
            variable=variable,
            width=width,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            button_color=COLORS["border"],
            button_hover_color=COLORS["accent"],
            dropdown_fg_color=COLORS["bg_card"],
            dropdown_hover_color=COLORS["bg_dark"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        combo.grid(row=row, column=1, pady=8, sticky="w")

    def _create_entry_row_with_help(
        self, parent, label: str, variable: ctk.StringVar, row: int,
        help_text: str = "", width: int = 120
    ) -> None:
        """설정 행 생성 (Entry + 도움말)"""
        # 레이블 프레임
        label_frame = ctk.CTkFrame(parent, fg_color="transparent")
        label_frame.grid(row=row, column=0, padx=(0, 15), pady=8, sticky="w")

        self.create_label(label_frame, text=label, style="caption").pack(anchor="w")
        if help_text:
            ctk.CTkLabel(
                label_frame,
                text=help_text,
                font=ctk.CTkFont(size=10),
                text_color=COLORS["text_muted"],
            ).pack(anchor="w")

        entry = ctk.CTkEntry(
            parent,
            textvariable=variable,
            width=width,
            height=32,
            fg_color=COLORS["bg_dark"],
            border_color=COLORS["border"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        entry.grid(row=row, column=1, pady=8, sticky="w")

    def _create_checkbox_with_help(
        self, parent, text: str, variable: ctk.BooleanVar, help_text: str = ""
    ) -> ctk.CTkCheckBox:
        """체크박스 생성 (도움말 포함)"""
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.pack(anchor="w", pady=6)

        checkbox = ctk.CTkCheckBox(
            frame,
            text=text,
            variable=variable,
            fg_color=COLORS["accent"],
            hover_color=COLORS["accent_hover"],
            text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=13),
        )
        checkbox.pack(side="left")

        if help_text:
            ctk.CTkLabel(
                frame,
                text=f"  ({help_text})",
                font=ctk.CTkFont(size=10),
                text_color=COLORS["text_muted"],
            ).pack(side="left")

        return checkbox

    def _load_settings(self) -> None:
        """설정 로드"""
        config = get_config()

        # 일반 설정
        self._confirm_var.set(config.ui.confirm_before_run)
        self._minimize_var.set(config.ui.minimize_on_run)
        self._tooltips_var.set(config.ui.show_tooltips)
        self._pc_number_var.set(str(getattr(config.system, "pc_number", "") or ""))
        self._shutdown_enabled_var.set(bool(getattr(config.system, "shutdown_enabled", True)))
        self._shutdown_time_var.set(str(getattr(config.system, "shutdown_time", "00:00") or "00:00"))
        self._shutdown_force_var.set(bool(getattr(config.system, "shutdown_force", True)))
        notification = getattr(config, "notification", None)
        if notification is not None:
            self._discord_enabled_var.set(bool(getattr(notification, "discord_enabled", False)))
            self._discord_webhook_var.set(str(getattr(notification, "discord_webhook_url", "") or ""))
            self._discord_notify_stuck_var.set(bool(getattr(notification, "discord_notify_on_stuck", True)))
            self._discord_notify_failure_var.set(bool(getattr(notification, "discord_notify_on_failure", True)))
            self._discord_stuck_seconds_var.set(str(getattr(notification, "discord_stuck_seconds", 180) or 180))
            self._discord_cooldown_seconds_var.set(str(getattr(notification, "discord_cooldown_seconds", 300) or 300))
            if hasattr(self, "_discord_test_status_label"):
                self._discord_test_status_label.configure(
                    text="ON" if bool(getattr(notification, "discord_enabled", False)) else "OFF",
                    text_color=COLORS["success"] if bool(getattr(notification, "discord_enabled", False)) else COLORS["text_muted"],
                )
        self._refresh_shutdown_status_label()

        # 창 모드 (이전 값 호환: small→play, medium/large→editor)
        old_to_new = {"small": "play", "medium": "editor", "large": "editor"}
        current_mode = old_to_new.get(config.ui.window_mode, config.ui.window_mode)
        mode_map = {"play": "플레이 모드", "editor": "에디터 모드"}
        self._window_mode_var.set(mode_map.get(current_mode, "에디터 모드"))

        # 관리자 권한 설정
        self._run_as_admin_var.set(config.ui.run_as_admin)

        # 아두이노 설정
        self._arduino_enabled_var.set(config.arduino.enabled)
        self._arduino_auto_var.set(config.arduino.auto_connect)
        self._arduino_require_playback_var.set(getattr(config.arduino, "require_for_playback", True))
        self._arduino_strict_var.set(getattr(config.arduino, "strict_mode", True))
        self._arduino_port_var.set(config.arduino.com_port)
        self._arduino_baud_var.set(str(config.arduino.baud_rate))

        # 재생 설정
        self._speed_var.set(str(config.player.speed_multiplier))
        self._wait_var.set(str(config.player.default_wait_ms))
        self._retry_var.set(str(config.player.retry_count))
        self._stop_key_var.set(config.player.emergency_stop_key)
        self._auto_start_var.set(config.ui.auto_start)
        self._auto_run_enabled_var.set(config.player.auto_run_enabled)
        self._pumpkin_action_enabled_var.set(
            bool(getattr(config.player, "pumpkin_action_enabled", True))
        )
        self._login_action_repeat_count_var.set(
            str(getattr(config.player, "login_action_repeat_count", 4) or 4)
        )

        # 자동실행 그룹 설정
        self._seq_groups = normalize_plan_sequence_groups(config.player, mutate=True)
        self._seq_active_group_id = getattr(config.player, "active_plan_sequence_group_id", "") or (
            self._seq_groups[0]["group_id"] if self._seq_groups else ""
        )
        active_index = 0
        for index, group in enumerate(self._seq_groups):
            if group.get("group_id") == self._seq_active_group_id:
                active_index = index
                break
        self._seq_render_groups(active_index)

        # 일반 설정 - 프로그램 이름
        self._app_name_var.set(config.ui.app_name)

        # 업데이트 설정
        self._github_repo_var.set(getattr(config.update, "github_repo", "") or "")
        self._auto_update_var.set(bool(getattr(config.update, "auto_check", False)))
        if hasattr(self, "_last_update_label") and config.update.last_update:
            self._last_update_label.configure(text=f"마지막 업데이트: {config.update.last_update}")
        if hasattr(self, "_update_status_icon") and hasattr(self, "_update_status_label"):
            repo = getattr(config.update, "github_repo", "") or ""
            if repo:
                self._update_status_icon.configure(text="✅")
                self._update_status_label.configure(
                    text=f"저장소: {repo}",
                    text_color=COLORS["text_secondary"],
                )
            else:
                self._update_status_icon.configure(text="ℹ️")
                self._update_status_label.configure(
                    text="저장소를 입력하세요",
                    text_color=COLORS["text_muted"],
                )

        logger.debug("설정 로드 완료")

    def _save_settings(self) -> bool:
        """설정 저장"""
        baseline = copy.deepcopy(get_config())
        config = copy.deepcopy(baseline)
        validation_errors = []

        # 일반 설정
        config.ui.confirm_before_run = self._confirm_var.get()
        config.ui.minimize_on_run = self._minimize_var.get()
        config.ui.show_tooltips = self._tooltips_var.get()
        config.ui.run_as_admin = self._run_as_admin_var.get()
        from ..utils.shutdown_scheduler import normalize_shutdown_time
        config.system.pc_number = self._pc_number_var.get().strip()
        notification = config.notification
        notification.discord_enabled = bool(self._discord_enabled_var.get())
        notification.discord_webhook_url = self._discord_webhook_var.get().strip()
        notification.discord_notify_on_stuck = bool(self._discord_notify_stuck_var.get())
        notification.discord_notify_on_failure = bool(self._discord_notify_failure_var.get())
        stuck_seconds = self._parse_int(self._discord_stuck_seconds_var.get(), 10, 86400, "디스코드 멈춤 감지 시간")
        if stuck_seconds is not None:
            notification.discord_stuck_seconds = stuck_seconds
        else:
            validation_errors.append("디스코드 멈춤 감지 시간은 10-86400초 사이여야 합니다")
        cooldown_seconds = self._parse_int(self._discord_cooldown_seconds_var.get(), 10, 86400, "디스코드 재알림 간격")
        if cooldown_seconds is not None:
            notification.discord_cooldown_seconds = cooldown_seconds
        else:
            validation_errors.append("디스코드 재알림 간격은 10-86400초 사이여야 합니다")
        if notification.discord_enabled and not is_valid_discord_webhook_url(notification.discord_webhook_url):
            validation_errors.append("디스코드 알림을 사용하려면 올바른 웹훅 URL이 필요합니다")
        try:
            shutdown_time = normalize_shutdown_time(self._shutdown_time_var.get())
        except ValueError as e:
            shutdown_time = getattr(config.system, "shutdown_time", "00:00")
            validation_errors.append(f"PC 자동종료 시간 오류: {e}")
        config.system.shutdown_enabled = bool(self._shutdown_enabled_var.get())
        config.system.shutdown_time = shutdown_time
        config.system.shutdown_force = bool(self._shutdown_force_var.get())

        # 창 모드
        mode_map = {"플레이 모드": "play", "에디터 모드": "editor"}
        config.ui.window_mode = mode_map.get(self._window_mode_var.get(), "editor")

        # 아두이노 설정
        config.arduino.enabled = self._arduino_enabled_var.get()
        config.arduino.auto_connect = self._arduino_auto_var.get()
        config.arduino.require_for_playback = self._arduino_require_playback_var.get()
        config.arduino.strict_mode = self._arduino_strict_var.get()
        config.arduino.com_port = self._arduino_port_var.get()
        baud_rate = self._parse_int(self._arduino_baud_var.get(), 300, 115200, "Baud Rate")
        if baud_rate is not None:
            config.arduino.baud_rate = baud_rate
        else:
            validation_errors.append("Baud Rate는 300-115200 사이 숫자여야 합니다")

        # 재생 설정 (검증 포함)
        speed = self._parse_float(self._speed_var.get(), 0.1, 10.0, "재생 속도")
        if speed is not None:
            config.player.speed_multiplier = speed
        else:
            validation_errors.append("재생 속도는 0.1-10.0 사이의 숫자여야 합니다")

        wait_ms = self._parse_int(self._wait_var.get(), 0, 60000, "대기 시간")
        if wait_ms is not None:
            config.player.default_wait_ms = wait_ms
        else:
            validation_errors.append("대기 시간은 0-60000ms 사이의 숫자여야 합니다")

        retry_count = self._parse_int(self._retry_var.get(), 0, 100, "재시도 횟수")
        if retry_count is not None:
            config.player.retry_count = retry_count
        else:
            validation_errors.append("재시도 횟수는 0-100 사이의 숫자여야 합니다")

        config.player.emergency_stop_key = self._stop_key_var.get()
        config.player.auto_run_enabled = self._auto_run_enabled_var.get()
        config.player.pumpkin_action_enabled = bool(self._pumpkin_action_enabled_var.get())
        login_repeat_count = self._parse_int(
            self._login_action_repeat_count_var.get(),
            1,
            1000,
            "로그인 횟수",
        )
        if login_repeat_count is not None:
            config.player.login_action_repeat_count = login_repeat_count
        else:
            validation_errors.append("로그인 횟수는 1-1000 사이 숫자여야 합니다.")
        self._seq_write_groups_to_config(config)

        # 자동 시작 설정
        old_startup_entry_name = get_startup_entry_name(config.ui)
        new_auto_start = self._auto_start_var.get()
        old_auto_start = config.ui.auto_start
        config.ui.auto_start = new_auto_start

        # 외관 설정
        old_app_name = config.ui.app_name
        app_name = self._app_name_var.get().strip()
        if app_name:
            config.ui.app_name = app_name
        config.ui.random_name_mode = False
        config.ui.random_name_alias = ""

        # 업데이트 설정
        repo = self._github_repo_var.get().strip()
        if repo and ("/" not in repo or repo.count("/") != 1):
            validation_errors.append("GitHub 저장소 형식은 username/repository 여야 합니다")
        else:
            config.update.github_repo = repo
        config.update.auto_check = bool(self._auto_update_var.get())

        # 검증 오류가 있으면 표시
        if validation_errors:
            error_msg = "\n".join(validation_errors)
            self._show_message(MESSAGES["error"], f"설정값 오류:\n{error_msg}")
            return False

        # 저장
        if save_config(config, baseline=baseline):
            logger.info("설정 저장 완료")
            schedule_ok = self._sync_shutdown_schedule_from_settings()
            if new_auto_start != old_auto_start or old_app_name != config.ui.app_name:
                self._update_auto_start_registry(
                    new_auto_start,
                    extra_candidates=[old_app_name, old_startup_entry_name],
                )
            top = self.winfo_toplevel()
            if hasattr(top, "update_title"):
                top.update_title()
            if schedule_ok is False:
                return False
            self._show_message(MESSAGES["success"], SETTINGS["changes_saved"])
            return True
        else:
            detail = config_manager.get_load_error()
            logger.error("설정 저장 실패: %s", detail or "알 수 없는 저장 오류")
            self._show_message(MESSAGES["error"], "설정 저장에 실패했습니다.\n" + detail)
            return False
    def _refresh_shutdown_status_label(self) -> None:
        """PC 자동종료 작업 등록 상태를 설정 화면에 표시한다."""
        if not hasattr(self, "_shutdown_status_label"):
            return
        from ..app import get_thread_pool
        from ..utils.shutdown_scheduler import get_shutdown_task_status

        request = get_thread_pool().submit(get_shutdown_task_status)
        self._shutdown_query = request

        def apply_status():
            if self._stop_flag.is_set() or self._shutdown_query is not request:
                return
            if not request.done():
                self.after(60, apply_status)
                return
            try:
                result = request.result()
                color = COLORS["success"] if result.ok else COLORS["warning"]
                if result.status in ("미등록", "미지원"):
                    color = COLORS["text_muted"]
                self._shutdown_status_label.configure(text=result.status, text_color=color)
            except Exception as exc:
                self._shutdown_status_label.configure(text="상태 오류", text_color=COLORS["error"])
                logger.warning(f"[PC자동종료] 상태 확인 실패: {exc}")

        self.after(30, apply_status)

    def _sync_shutdown_schedule_from_settings(self) -> bool:
        """저장된 환경설정을 Windows 작업 스케줄러에 즉시 반영한다."""
        # A pending read must not overwrite the newer sync result.
        self._shutdown_query = None
        try:
            from ..utils.shutdown_scheduler import sync_shutdown_task_from_config

            result = sync_shutdown_task_from_config(get_config().system)
            color = COLORS["success"] if result.ok else COLORS["error"]
            if result.status in ("미등록", "미지원"):
                color = COLORS["text_muted"] if result.ok else COLORS["warning"]
            if hasattr(self, "_shutdown_status_label"):
                self._shutdown_status_label.configure(text=result.status, text_color=color)
            if result.ok:
                logger.info(f"[PC자동종료] 설정 반영 완료: {result.status} {result.detail}")
                return True
            logger.warning(f"[PC자동종료] 설정 반영 실패: {result.status} {result.detail}")
            detail = f"{result.status} {result.detail}".strip()
        except Exception as e:
            if hasattr(self, "_shutdown_status_label"):
                self._shutdown_status_label.configure(text="등록 오류", text_color=COLORS["error"])
            logger.error(f"[PC자동종료] 설정 반영 예외: {e}", exc_info=True)
            detail = str(e)
        self._show_message(
            MESSAGES["error"],
            f"설정은 저장됐지만 Windows 예약을 확인해야 합니다.\n{detail}\n"
            "이전 예약이 남아 있을 수 있습니다. 작업 스케줄러를 확인해 주세요.",
        )
        return False

    def _adjust_login_action_repeat_count(self, delta: int) -> None:
        """로그인 횟수 스테퍼를 1-1000 범위에서 조정한다."""
        try:
            current = int(self._login_action_repeat_count_var.get())
        except (TypeError, ValueError):
            current = 4
        self._login_action_repeat_count_var.set(str(max(1, min(1000, current + delta))))

    def _parse_int(self, value: str, min_val: int, max_val: int, field_name: str) -> Optional[int]:
        """정수값 파싱 및 범위 검증"""
        try:
            parsed = int(value)
            if min_val <= parsed <= max_val:
                return parsed
            logger.warning(f"{field_name} 범위 초과: {parsed} (허용: {min_val}-{max_val})")
            return None
        except (ValueError, TypeError):
            logger.warning(f"{field_name} 변환 실패: {value}")
            return None

    def _parse_float(self, value: str, min_val: float, max_val: float, field_name: str) -> Optional[float]:
        """실수값 파싱 및 범위 검증"""
        try:
            parsed = float(value)
            if min_val <= parsed <= max_val:
                return parsed
            logger.warning(f"{field_name} 범위 초과: {parsed} (허용: {min_val}-{max_val})")
            return None
        except (ValueError, TypeError):
            logger.warning(f"{field_name} 변환 실패: {value}")
            return None

    def _get_auto_start_entry_candidates(self) -> list[str]:
        return get_auto_start_entry_candidates(get_config().ui)

    def _update_auto_start_registry(self, enable: bool, extra_candidates: Optional[list[str]] = None) -> None:
        """윈도우 시작시 자동실행 레지스트리 설정"""
        result = sync_auto_start_registry(
            get_config().ui,
            enable,
            extra_candidates=extra_candidates,
        )
        if not result.ok:
            logger.error(f"[자동시작] 레지스트리 설정 실패: {result.detail}")
            self._show_message("오류", f"자동시작 설정 실패: {result.detail}")

    def _reset_settings(self) -> None:
        """설정 초기화"""
        reset_message = (
            "모든 설정을 기본값으로 되돌립니다.\n\n"
            "초기화되는 항목:\n"
            "• 녹화 설정 (FPS, 화질 등)\n"
            "• 재생 설정 (속도, 대기시간 등)\n"
            "• 외관 설정 (테마)\n\n"
            "계속하시겠습니까?"
        )
        if self._ask_confirmation("설정 초기화", reset_message):
            try:
                config_manager.reset()
            except (OSError, TypeError, ValueError) as exc:
                logger.error("설정 초기화 실패: %s", exc)
                self._show_message("초기화 실패", "원본을 보존했으며 초기화를 완료하지 못했습니다.")
                return
            self._load_settings()
            logger.info("설정 초기화 완료")
            self._show_message("초기화 완료", "모든 설정이 기본값으로 복원되었습니다.")

    def _show_message(self, title: str, message: str) -> None:
        """메시지 표시"""
        from tkinter import messagebox

        messagebox.showinfo(title, message)

    def _ask_confirmation(self, title: str, message: str) -> bool:
        """확인 대화상자"""
        from tkinter import messagebox

        return messagebox.askyesno(title, message)

    def _test_pyautogui(self) -> None:
        """pyautogui moveTo 테스트 (백그라운드 스레드에서 실행)"""
        import pyautogui
        import time
        import threading
        from tkinter import messagebox

        # 안내 메시지
        if not messagebox.askyesno(
            "마우스 테스트",
            "테스트 시작 전 창이 최소화됩니다.\n"
            "3초 후 마우스가 자동으로 움직입니다.\n\n"
            "테스트 중 마우스를 만지지 마세요!\n\n"
            "시작하시겠습니까?"
        ):
            return

        # 창 최소화
        top = self.winfo_toplevel()
        top.iconify()

        def _run_test():
            """백그라운드에서 마우스 테스트 실행"""
            time.sleep(0.5)

            # 카운트다운
            for i in range(3, 0, -1):
                logger.info(f"테스트 시작까지 {i}초...")
                time.sleep(1)

            results = []
            screen_w, screen_h = pyautogui.size()
            results.append(f"화면 크기: {screen_w} x {screen_h}")
            results.append(f"시작 위치: {pyautogui.position()}")
            results.append("")

            # 테스트할 좌표들
            test_coords = [
                (100, 100, "좌상단"),
                (screen_w // 2, screen_h // 2, "중앙"),
                (screen_w - 100, 100, "우측 y=100"),
                (screen_w - 100, 300, "우측 y=300"),
                (screen_w - 100, screen_h // 2, "우측 중앙"),
                (2000, 540, "x=2000"),
                (2200, 540, "x=2200"),
                (2400, 540, "x=2400"),
            ]

            for x, y, name in test_coords:
                pyautogui.moveTo(x, y, duration=0.2)
                time.sleep(0.1)
                actual = pyautogui.position()

                diff_x = abs(actual.x - x)
                diff_y = abs(actual.y - y)

                if diff_x <= 5 and diff_y <= 5:
                    results.append(f"✓ {name} ({x}, {y}) - 성공")
                else:
                    results.append(f"✗ {name} ({x}, {y}) - 실패!")
                    results.append(f"   실제 위치: ({actual.x}, {actual.y})")
                    results.append(f"   오차: x={diff_x}, y={diff_y}")

            # 결과 표시
            result_text = "\n".join(results)
            logger.info(f"pyautogui 테스트 결과:\n{result_text}")

            # 메인 스레드에서 창 복원 및 결과 표시
            def _show_results():
                top.deiconify()
                top.lift()
                self._show_test_results(result_text)

            try:
                self._post_ui(_show_results)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_run_test, daemon=True).start()

    def _show_test_results(self, result_text: str) -> None:
        """마우스 테스트 결과 다이얼로그 표시"""
        dialog = ctk.CTkToplevel(self)
        dialog.title("마우스 이동 테스트 결과")
        dialog.geometry("400x350")
        dialog.resizable(False, False)
        dialog.configure(fg_color=COLORS["bg_dark"])
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()

        # 중앙 배치
        dialog.update_idletasks()
        x = (dialog.winfo_screenwidth() - 400) // 2
        y = (dialog.winfo_screenheight() - 350) // 2
        dialog.geometry(f"+{x}+{y}")

        # 텍스트 영역
        text_box = ctk.CTkTextbox(
            dialog,
            width=360,
            height=250,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color=COLORS["bg_card"],
            text_color=COLORS["text_primary"],
        )
        text_box.pack(padx=20, pady=(20, 10))
        text_box.insert("1.0", result_text)

        # 버튼 프레임
        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=(0, 20))

        def copy_to_clipboard():
            dialog.clipboard_clear()
            dialog.clipboard_append(result_text)
            copy_btn.configure(text="복사됨!")
            def reset_button_text():
                try:
                    copy_btn.configure(text="복사")
                except (tk.TclError, RuntimeError):
                    pass
            dialog.after(1500, reset_button_text)

        copy_btn = ctk.CTkButton(
            btn_frame, text="복사", command=copy_to_clipboard,
            width=80, height=32, fg_color=COLORS["accent"]
        )
        copy_btn.pack(side="left")

        close_btn = ctk.CTkButton(
            btn_frame, text="닫기", command=dialog.destroy,
            width=80, height=32, fg_color=COLORS["bg_card"]
        )
        close_btn.pack(side="right")

    def _run_full_test(self) -> None:
        """전체 기능 테스트 실행"""
        from ..utils.self_test import get_self_tester, TestStatus

        # 테스트 결과 다이얼로그 생성
        dialog = ctk.CTkToplevel(self)
        dialog.title("전체 기능 테스트")
        dialog.geometry("550x500")
        dialog.resizable(True, True)
        dialog.configure(fg_color=COLORS["bg_dark"])
        dialog.transient(self.winfo_toplevel())

        # 중앙 배치
        dialog.update_idletasks()
        x = (dialog.winfo_screenwidth() - 550) // 2
        y = (dialog.winfo_screenheight() - 500) // 2
        dialog.geometry(f"+{x}+{y}")

        # 헤더
        header_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        header_frame.pack(fill="x", padx=20, pady=(15, 10))

        ctk.CTkLabel(
            header_frame,
            text="전체 기능 테스트",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=COLORS["text_primary"],
        ).pack(side="left")

        self._test_status_label = ctk.CTkLabel(
            header_frame,
            text="준비 중...",
            font=ctk.CTkFont(size=12),
            text_color=COLORS["text_muted"],
        )
        self._test_status_label.pack(side="right")

        # 프로그레스 바
        self._test_progress = ctk.CTkProgressBar(
            dialog,
            width=510,
            height=8,
            fg_color=COLORS["bg_card"],
            progress_color=COLORS["accent"],
        )
        self._test_progress.pack(padx=20, pady=(0, 10))
        self._test_progress.set(0)

        # 결과 텍스트 영역
        self._test_textbox = ctk.CTkTextbox(
            dialog,
            width=510,
            height=340,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color=COLORS["bg_card"],
            text_color=COLORS["text_primary"],
        )
        self._test_textbox.pack(padx=20, pady=(0, 10))

        # 버튼 프레임
        btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20, pady=(0, 15))

        def copy_to_clipboard():
            text = self._test_textbox.get("1.0", "end-1c")
            dialog.clipboard_clear()
            dialog.clipboard_append(text)
            copy_btn.configure(text="복사됨!")
            dialog.after(1500, lambda: copy_btn.configure(text="결과 복사"))

        copy_btn = ctk.CTkButton(
            btn_frame, text="결과 복사", command=copy_to_clipboard,
            width=100, height=32, fg_color=COLORS["accent"]
        )
        copy_btn.pack(side="left")

        close_btn = ctk.CTkButton(
            btn_frame, text="닫기", command=dialog.destroy,
            width=80, height=32, fg_color=COLORS["bg_card"]
        )
        close_btn.pack(side="right")

        # 테스트 실행
        tester = get_self_tester()
        self._test_count = 0
        self._total_tests = 11  # 총 테스트 개수

        def on_progress(test_name: str, result):
            """테스트 진행 콜백"""
            try:
                if result.status == TestStatus.RUNNING:
                    self._test_status_label.configure(text=f"테스트 중: {test_name}")
                else:
                    self._test_count += 1
                    progress = self._test_count / self._total_tests
                    self._test_progress.set(progress)

                    # 결과 추가
                    status_icon = {
                        TestStatus.PASSED: "✓",
                        TestStatus.FAILED: "✗",
                        TestStatus.SKIPPED: "○",
                    }.get(result.status, "?")

                    color = {
                        TestStatus.PASSED: COLORS["success"],
                        TestStatus.FAILED: COLORS["error"],
                        TestStatus.SKIPPED: COLORS["text_muted"],
                    }.get(result.status, COLORS["text_primary"])

                    line = f"{status_icon} {result.name}"
                    if result.duration_ms > 0:
                        line += f" ({result.duration_ms:.0f}ms)"
                    line += "\n"

                    if result.message:
                        line += f"   {result.message}\n"

                    if result.details:
                        for key, value in result.details.items():
                            line += f"   {key}: {value}\n"

                    line += "\n"

                    self._test_textbox.insert("end", line)
                    self._test_textbox.see("end")

            except Exception as e:
                logger.warning(f"진행 콜백 오류: {e}")

        def on_complete(results):
            """테스트 완료 콜백"""
            try:
                passed = sum(1 for r in results if r.status == TestStatus.PASSED)
                failed = sum(1 for r in results if r.status == TestStatus.FAILED)
                total = len(results)

                self._test_progress.set(1)

                summary = "=" * 40 + "\n"
                summary += f"테스트 완료: {passed}/{total} 성공"
                if failed > 0:
                    summary += f", {failed} 실패"
                summary += "\n" + "=" * 40 + "\n"

                self._test_textbox.insert("end", summary)
                self._test_textbox.see("end")

                if failed > 0:
                    self._test_status_label.configure(
                        text=f"완료 - {failed}개 실패",
                        text_color=COLORS["error"],
                    )
                else:
                    self._test_status_label.configure(
                        text="모든 테스트 통과!",
                        text_color=COLORS["success_text"],
                    )
            except Exception as e:
                logger.warning(f"완료 콜백 오류: {e}")

        # 콜백을 메인 스레드에서 실행하도록 래핑
        def safe_on_progress(test_name, result):
            dialog.after(0, lambda: on_progress(test_name, result))

        def safe_on_complete(results):
            dialog.after(0, lambda: on_complete(results))

        tester.set_callbacks(
            on_progress=safe_on_progress,
            on_complete=safe_on_complete,
        )

        # 헤더 추가
        self._test_textbox.insert("1.0", "자체 테스트 시작...\n\n")

        # 테스트 실행 (비동기)
        tester.run_all_tests(async_mode=True)

    def _scan_com_ports(self) -> None:
        """COM 포트 스캔"""
        try:
            import serial.tools.list_ports
            ports = serial.tools.list_ports.comports()
            port_list = []

            for port in ports:
                # 포트 이름과 설명 표시
                port_info = port.device
                if port.description and port.description != "n/a":
                    port_info = f"{port.device}"
                port_list.append(port_info)

            if port_list:
                self._arduino_port_combo.configure(values=port_list)
                # 현재 선택된 값이 목록에 없으면 첫 번째 포트 선택
                current = self._arduino_port_var.get()
                if current not in port_list:
                    self._arduino_port_var.set(port_list[0])
                logger.info(f"COM 포트 스캔 완료: {port_list}")
            else:
                self._arduino_port_combo.configure(values=["포트 없음"])
                self._arduino_port_var.set("포트 없음")
                logger.warning("사용 가능한 COM 포트 없음")

        except ImportError:
            logger.error("pyserial 미설치. pip install pyserial 실행 필요")
            self._arduino_port_combo.configure(values=["pyserial 필요"])
            self._arduino_port_var.set("pyserial 필요")
        except Exception as e:
            logger.error(f"COM 포트 스캔 오류: {e}")
            self._arduino_port_combo.configure(values=["스캔 오류"])
            self._arduino_port_var.set("스캔 오류")

    def _test_arduino_connection(self) -> None:
        """아두이노 연결 테스트"""
        from tkinter import messagebox

        port = self._arduino_port_var.get()
        baud = self._arduino_baud_var.get()

        if not port or port in ["포트 없음", "pyserial 필요", "스캔 오류", ""]:
            messagebox.showwarning("연결 테스트", "유효한 COM 포트를 선택하세요.")
            return

        try:
            baud_rate = int(baud)
        except ValueError:
            messagebox.showwarning("연결 테스트", "유효한 Baud Rate를 입력하세요.")
            return

        try:
            import serial
            # 연결 시도
            ser = serial.Serial(port, baud_rate, timeout=2)

            # 연결 성공
            if ser.is_open:
                # Arduino Leonardo 리셋 대기 (Leonardo는 연결 시 자동 리셋됨)
                import time
                time.sleep(0.5)

                # 간단한 테스트: 데이터 송수신 시도
                # Leonardo HID의 경우 특별한 응답이 없을 수 있음
                ser.close()

                messagebox.showinfo(
                    "연결 테스트",
                    f"아두이노 연결 성공!\n\n"
                    f"포트: {port}\n"
                    f"Baud Rate: {baud_rate}\n\n"
                    f"아두이노가 정상적으로 연결되었습니다."
                )
                logger.info(f"아두이노 연결 테스트 성공: {port} @ {baud_rate}")
            else:
                messagebox.showerror("연결 테스트", f"포트 열기 실패: {port}")

        except ImportError:
            messagebox.showerror(
                "연결 테스트",
                "pyserial이 설치되지 않았습니다.\n\n"
                "터미널에서 다음 명령을 실행하세요:\n"
                "pip install pyserial"
            )
        except serial.SerialException as e:
            messagebox.showerror(
                "연결 테스트",
                f"연결 실패: {port}\n\n"
                f"오류: {str(e)}\n\n"
                f"• 아두이노가 연결되어 있는지 확인하세요\n"
                f"• 다른 프로그램이 포트를 사용 중인지 확인하세요\n"
                f"• 올바른 COM 포트를 선택했는지 확인하세요"
            )
            logger.error(f"아두이노 연결 실패: {e}")
        except Exception as e:
            messagebox.showerror("연결 테스트", f"예상치 못한 오류: {str(e)}")
            logger.error(f"아두이노 연결 테스트 오류: {e}")

    def _toggle_arduino_connection(self) -> None:
        """아두이노 연결/해제 토글"""
        if self._arduino_serial and self._arduino_serial.is_open:
            self._disconnect_arduino()
        else:
            self._connect_arduino()

    def _connect_arduino(self) -> None:
        """아두이노 연결 (펌웨어 자동 업로드 포함)"""
        port = self._arduino_port_var.get()
        baud = self._arduino_baud_var.get()

        if not port or port in ["포트 없음", "pyserial 필요", "스캔 오류", ""]:
            self._update_arduino_status(False, "포트를 선택하세요")
            return

        try:
            baud_rate = int(baud)
        except ValueError:
            self._update_arduino_status(False, "잘못된 Baud Rate")
            return

        # 별도 스레드에서 연결 (UI 블로킹 방지)
        import threading
        thread = threading.Thread(
            target=self._connect_arduino_thread,
            args=(port, baud_rate),
            daemon=True
        )
        thread.start()

    def _connect_arduino_thread(self, port: str, baud_rate: int) -> None:
        """아두이노 연결 스레드"""
        import time
        import traceback

        # pyserial 임포트
        try:
            import serial
        except ImportError:
            self._post_ui(lambda: self._update_arduino_status(False, "pyserial 미설치"))
            return

        # UI 업데이트
        self._post_ui(lambda: self._update_arduino_status(False, "연결 중..."))

        try:
            # 이전 연결 정리
            if self._arduino_serial:
                try:
                    self._arduino_serial.close()
                except (OSError, serial.SerialException):
                    pass
                self._arduino_serial = None

            # 시리얼 연결
            logger.info(f"아두이노 연결 시도: {port} @ {baud_rate}")
            ser = serial.Serial(
                port=port,
                baudrate=baud_rate,
                timeout=2,
                write_timeout=2,
                dsrdtr=False,
                rtscts=False
            )

            if not ser.is_open:
                self._post_ui(lambda: self._update_arduino_status(False, "포트 열기 실패"))
                return

            self._arduino_serial = ser

            # Leonardo 리셋
            logger.info("Leonardo 리셋 중...")
            ser.dtr = False
            time.sleep(0.1)
            ser.dtr = True
            time.sleep(2)
            ser.reset_input_buffer()

            # 펌웨어 확인 (PING + 필수 기능 테스트)
            logger.info("펌웨어 확인 중...")
            firmware_ok, firmware_status = self._check_firmware_status(ser)

            if not firmware_ok:
                # 펌웨어 없음/구형 - 자동 업로드 시도
                status_text = "펌웨어 업데이트 중..." if firmware_status == "outdated" else "펌웨어 업로드 중..."
                self._post_ui(lambda s=status_text: self._update_arduino_status(False, s))
                logger.info(f"펌웨어 상태={firmware_status}, 자동 업로드 시작")

                ser.close()
                self._arduino_serial = None

                # 펌웨어 업로드
                try:
                    from ..utils.arduino_uploader import upload_firmware

                    def progress_cb(msg):
                        self._post_ui(lambda m=msg: self._update_arduino_status(False, m))

                    success, message = upload_firmware(port, progress_cb)

                    if not success:
                        self._post_ui(lambda m=message[:40]: self._update_arduino_status(False, f"업로드 실패: {m}"))
                        logger.error(f"펌웨어 업로드 실패: {message}")
                        return
                except Exception as upload_err:
                    self._post_ui(lambda: self._update_arduino_status(False, "펌웨어 업로드 오류"))
                    logger.error(f"펌웨어 업로드 예외: {upload_err}")
                    return

                # 업로드 후 재연결
                time.sleep(3)
                logger.info("업로드 후 재연결...")

                ser = serial.Serial(
                    port=port,
                    baudrate=baud_rate,
                    timeout=2,
                    write_timeout=2,
                    dsrdtr=False,
                    rtscts=False
                )
                self._arduino_serial = ser

                time.sleep(2)
                ser.reset_input_buffer()
                firmware_ok, firmware_status = self._check_firmware_status(ser)

            # ArduinoHID 인스턴스 연결 (재생 시 사용)
            try:
                from ..utils.arduino_hid import get_arduino_hid
                arduino_hid = get_arduino_hid()
                if arduino_hid:
                    arduino_hid._serial = self._arduino_serial
                    arduino_hid._connected = True
                    arduino_hid._port = port
                    arduino_hid._baud_rate = baud_rate
                    arduino_hid._supports_mouse_move = firmware_ok
                    arduino_hid._supports_key_combo_tap = firmware_ok
            except Exception as hid_err:
                logger.warning(f"ArduinoHID 설정 실패 (무시): {hid_err}")

            # 결과 표시
            if firmware_ok:
                self._post_ui(lambda p=port: self._update_arduino_status(True, f"{p} 연결됨 (HID 준비)"))
                logger.info(f"아두이노 HID 연결 성공: {port}")
            else:
                self._post_ui(lambda p=port: self._update_arduino_status(True, f"{p} 연결됨 (펌웨어?)"))
                logger.warning(f"펌웨어 준비 미완료: {firmware_status}")

            # 설정 저장
            config = get_config()
            config.arduino.com_port = port
            config.arduino.baud_rate = baud_rate
            save_config()

        except PermissionError:
            logger.error(f"아두이노 연결 오류: 포트 접근 권한 없음\n{traceback.format_exc()}")
            self._post_ui(lambda: self._update_arduino_status(False, "포트 사용중"))
        except FileNotFoundError:
            logger.error(f"아두이노 연결 오류: 포트를 찾을 수 없음\n{traceback.format_exc()}")
            self._post_ui(lambda: self._update_arduino_status(False, "포트 없음"))
        except serial.SerialException as e:
            error_msg = str(e).lower()
            logger.error(f"아두이노 연결 오류: {e}\n{traceback.format_exc()}")
            if "permission" in error_msg or "access" in error_msg:
                self._post_ui(lambda: self._update_arduino_status(False, "포트 사용중"))
            elif "could not open port" in error_msg or "filenotfound" in error_msg:
                self._post_ui(lambda: self._update_arduino_status(False, "포트 없음"))
            else:
                short_msg = str(e)[:35]
                self._post_ui(lambda m=short_msg: self._update_arduino_status(False, f"실패: {m}"))
        except Exception as e:
            logger.error(f"아두이노 연결 오류: {e}\n{traceback.format_exc()}")
            short_msg = str(e)[:35]
            self._post_ui(lambda m=short_msg: self._update_arduino_status(False, f"실패: {m}"))

    def _check_firmware(self, ser) -> bool:
        """펌웨어 설치 확인 (호환용 wrapper)."""
        ok, _status = self._check_firmware_status(ser)
        return ok

    def _check_firmware_status(self, ser) -> tuple[bool, str]:
        """펌웨어가 현재 앱이 요구하는 기능까지 지원하는지 확인한다."""
        try:
            ser.reset_input_buffer()
            ser.write(b"PING\n")
            ser.flush()

            import time
            time.sleep(0.1)

            if not ser.in_waiting:
                return False, "missing"

            response = ser.readline().decode().strip()
            if response != "PONG":
                logger.warning(f"펌웨어 PING 응답 불일치: {response}")
                return False, "missing"

            # KQ는 키를 누르지 않는 기능 확인 명령이다. 구형 펌웨어는 PONG은 주지만 KQ를 모른다.
            ser.reset_input_buffer()
            ser.write(b"KQ\n")
            ser.flush()
            time.sleep(0.1)

            if not ser.in_waiting:
                logger.warning("펌웨어 구형/불일치: KQ 응답 없음")
                return False, "outdated"

            response = ser.readline().decode().strip()
            if response == "OK":
                return True, "current"

            logger.warning(f"펌웨어 구형/불일치: KQ 응답={response}")
            return False, "outdated"
        except Exception as e:
            logger.debug(f"펌웨어 확인 실패: {e}")
            return False, "missing"

    def _disconnect_arduino(self) -> None:
        """아두이노 연결 해제"""
        serial_ref = self._arduino_serial
        try:
            from ..utils.input_controller import get_input_controller
            from ..utils.arduino_hid import get_arduino_hid

            if not get_input_controller().release_all():
                logger.error("[InputSafety] settings Arduino disconnect reset was incomplete")

            arduino_hid = get_arduino_hid()
            hid_serial = getattr(arduino_hid, "_serial", None)
            if hid_serial is not None or arduino_hid.is_connected:
                arduino_hid.disconnect()

            # A reconnect race can leave the view and singleton holding
            # different serial objects. Release and close the view-owned one too.
            if serial_ref is not None and serial_ref is not hid_serial:
                try:
                    if getattr(serial_ref, "is_open", False):
                        serial_ref.write(b"KA\n")
                        serial_ref.flush()
                finally:
                    serial_ref.close()
            self._update_arduino_status(False, "연결 해제됨")
            logger.info("아두이노 연결 해제")
        except Exception as e:
            logger.error(f"아두이노 연결 해제 오류: {e}")
            self._update_arduino_status(False, "해제 오류")
        finally:
            self._arduino_serial = None

    def _update_arduino_status(self, connected: bool, message: str) -> None:
        """아두이노 연결 상태 UI 업데이트"""
        if connected:
            self._arduino_status_dot.configure(text_color=COLORS["success_text"])
            self._arduino_status_label.configure(
                text=message,
                text_color=COLORS["success_text"]
            )
            self._arduino_connect_btn.configure(
                text="해제",
                fg_color=COLORS["error"],
                hover_color=COLORS["danger_hover"]
            )
        else:
            self._arduino_status_dot.configure(text_color=COLORS["text_muted"])
            self._arduino_status_label.configure(
                text=message,
                text_color=COLORS["text_muted"]
            )
            self._arduino_connect_btn.configure(
                text="연결",
                fg_color=COLORS["success"],
                hover_color=COLORS["green_hover"]
            )

    def _upload_arduino_firmware(self) -> None:
        """펌웨어 수동 업로드"""
        from tkinter import messagebox

        port = self._arduino_port_var.get()
        if not port:
            messagebox.showwarning("경고", "COM 포트를 선택하세요.")
            return

        # 연결 중이면 먼저 해제
        if self._arduino_serial and self._arduino_serial.is_open:
            self._disconnect_arduino()

        # 버튼 비활성화
        self._arduino_upload_btn.configure(state="disabled", text="업로드 중...")
        self._arduino_connect_btn.configure(state="disabled")

        def upload_thread():
            try:
                from ..utils.arduino_uploader import upload_firmware

                def progress_cb(msg):
                    self._post_ui(lambda m=msg: self._arduino_status_label.configure(text=m))

                success, message = upload_firmware(port, progress_cb)

                if success:
                    self._post_ui(lambda: messagebox.showinfo("성공", "펌웨어 업로드 완료!\n재연결하세요."))
                    self._post_ui(lambda: self._update_arduino_status(False, "업로드 완료 - 재연결 필요"))
                else:
                    self._post_ui(lambda m=message: messagebox.showerror("실패", f"펌웨어 업로드 실패:\n{m}"))
                    self._post_ui(lambda: self._update_arduino_status(False, "업로드 실패"))

            except Exception as e:
                logger.error(f"펌웨어 업로드 오류: {e}")
                self._post_ui(lambda: messagebox.showerror("오류", f"펌웨어 업로드 오류:\n{e}"))
                self._post_ui(lambda: self._update_arduino_status(False, "업로드 오류"))
            finally:
                # 버튼 복구
                self._post_ui(lambda: self._arduino_upload_btn.configure(state="normal", text="펌웨어 업로드"))
                self._post_ui(lambda: self._arduino_connect_btn.configure(state="normal"))

        import threading
        thread = threading.Thread(target=upload_thread, daemon=True)
        thread.start()

    def _auto_connect_arduino(self) -> None:
        """자동 연결 시도 (설정에서 활성화된 경우)"""
        config = get_config()
        if config.arduino.enabled and config.arduino.auto_connect and config.arduino.com_port:
            self._arduino_port_var.set(config.arduino.com_port)
            self._arduino_baud_var.set(str(config.arduino.baud_rate))
            self._connect_arduino()

    def _restart_as_admin(self) -> None:
        """관리자 권한으로 재시작"""
        from tkinter import messagebox
        from ..utils.admin import is_admin, restart_as_admin

        if is_admin():
            messagebox.showinfo("관리자 권한", "이미 관리자 권한으로 실행 중입니다.")
            return

        if messagebox.askyesno(
            "관리자 권한으로 재시작",
            "관리자 권한으로 앱을 재시작합니다.\n\n"
            "현재 작업 중인 내용이 있다면 저장하세요.\n"
            "계속하시겠습니까?"
        ):
            restart_as_admin()
