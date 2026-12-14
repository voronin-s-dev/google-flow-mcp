import os
import sys
import io
import re
import time
import base64
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import List, Dict, Any, Optional
from playwright.sync_api import sync_playwright

if hasattr(sys.stdout, "buffer") and sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    except Exception:
        pass
if hasattr(sys.stderr, "buffer") and sys.stderr.encoding and sys.stderr.encoding.lower() != 'utf-8':
    try:
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    except Exception:
        pass

try:
    from PIL import Image, ImageFilter
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

from expander import expand_prompt, validate_aspect_ratio, format_camera_prompt

CDP_URL = "http://127.0.0.1:9222"
FLOW_URL = "https://flow.google.com"
BASE_DIR = Path(__file__).parent.resolve()
STORAGE_FILE = BASE_DIR / "storage_state.json"
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "GoogleFlowAgentProfile"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"

def is_cdp_available() -> bool:
    try:
        with urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False

def get_flow_context(p):
    """
    Создает или подключается к контексту браузера с поддержкой CDP, нативного профиля или сохраненной сессии.
    Возвращает кортеж (context, browser, is_headless).
    """
    if is_cdp_available():
        browser = p.chromium.connect_over_cdp(CDP_URL)
        return browser.contexts[0], browser, False

    if PROFILE_DIR.exists():
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            viewport={"width": 1920, "height": 1080}
        )
        return context, None, True

    if STORAGE_FILE.exists():
        browser = p.chromium.launch(
            channel="chrome",
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        )
        context = browser.new_context(
            storage_state=str(STORAGE_FILE),
            user_agent=USER_AGENT,
            viewport={"width": 1920, "height": 1080}
        )
        return context, browser, True

    raise RuntimeError(
        f"Авторизационные данные Google Flow не найдены. "
        "Запустите login.bat для однократного входа в Google-аккаунт."
    )

def get_or_create_page(context):
    for page in context.pages:
        if "flow.google.com" in page.url or "labs.google" in page.url:
            return page
    page = context.new_page()
    page.goto(FLOW_URL, wait_until="domcontentloaded", timeout=25000)
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass
    return page

def _open_projects_tab(page) -> None:
    """Переключает главную страницу Google Flow на вкладку 'Проекты' / 'Projects', если она не активна."""
    if page.locator("a[href*='/project/']").first.is_visible(timeout=1200):
        return
    if page.locator("button:has-text('Новый проект'), button:has-text('New project')").first.is_visible(timeout=500):
        return

    proj_tab = page.locator(
        "button:has-text('Проекты'), button:has-text('Projects'), button:has(mat-icon:has-text('grid_view'))"
    ).first
    if proj_tab.is_visible(timeout=4000):
        proj_tab.click(force=True)
        try:
            page.locator(
                "a[href*='/project/'], button:has-text('Новый проект'), button:has-text('New project')"
            ).first.wait_for(state="visible", timeout=5000)
        except Exception:
            page.wait_for_timeout(1500)


def ensure_in_project(page) -> bool:
    if "/project/" in page.url:
        return True

    _open_projects_tab(page)

    # 1. Поиск существующих карточек проектов
    cards = page.locator("a[href*='/project/']").all()
    if cards:
        cards[0].click()
        try:
            page.wait_for_url("**/project/**", timeout=15000)
            page.locator("flow-base-prompt-box").first.wait_for(state="visible", timeout=15000)
            return True
        except Exception:
            pass

    # 2. Поиск кнопки "Новый проект" / "New project"
    new_proj_btn = page.locator(
        "button:has-text('Новый проект'), button:has-text('New project'), [aria-label*='Новый проект' i], [aria-label*='New project' i]"
    ).first
    if new_proj_btn.is_visible(timeout=3000):
        new_proj_btn.click()
        try:
            page.wait_for_url("**/project/**", timeout=15000)
            page.locator("flow-base-prompt-box").first.wait_for(state="visible", timeout=15000)
            return True
        except Exception:
            pass

    create_btn = page.get_by_role("button", name="New").or_(page.get_by_role("button", name="Создать")).first
    if create_btn.is_visible(timeout=2000):
        create_btn.click()
        try:
            page.wait_for_url("**/project/**", timeout=15000)
            page.locator("flow-base-prompt-box").first.wait_for(state="visible", timeout=15000)
            return True
        except Exception:
            pass

    return "/project/" in page.url

def ensure_media_mode(page, media_type: str = "image") -> bool:
    """
    В новом интерфейсе Google Flow агент автоматически определяет тип генерации из промпта
    и использует настройки из 'Изображения по умолчанию' / 'Настройки видео по умолчанию'.
    Левая боковая панель (dashboard/image/movie) только фильтрует холст, поэтому не нажимаем её.
    """
    return True

def _resolve_model_pattern(model_name: str, is_video: bool) -> str:
    """Возвращает regex-паттерн для выбора модели в радио-списке Google Flow."""
    key = model_name.strip().lower().replace("-", "_").replace(" ", "_")
    if is_video:
        mapping = {
            "omni_1.2_flash": r"Omni\s+1\.2\s+Flash",
            "omni_1_2_flash": r"Omni\s+1\.2\s+Flash",
            "omni": r"Omni\s+1\.2\s+Flash",
            "veo_3.1_lite": r"Veo\s+3\.1",
            "veo_3_1_lite": r"Veo\s+3\.1",
            "veo_3.1": r"Veo\s+3\.1",
            "veo": r"Veo\s+3\.1",
        }
    else:
        mapping = {
            "nano_banana_3": r"Nano\s+Banana\s+3\b",
            "nano_banana_pro": r"Nano\s+Banana\s+3\b",
            "banana_3": r"Nano\s+Banana\s+3\b",
            "nano_banana_2.1": r"Nano\s+Banana\s+2\.1\b",
            "nano_banana_2_1": r"Nano\s+Banana\s+2\.1\b",
            "nano_banana_2_lite": r"Nano\s+Banana\s+2\s+Lite\b",
            "nano_banana_2.0_lite": r"Nano\s+Banana\s+2\s+Lite\b",
            "nano_banana_lite": r"Nano\s+Banana\s+2\s+Lite\b",
        }
    if key in mapping:
        return mapping[key]
    return re.escape(model_name.strip().replace("_", " "))

def configure_generation_settings(
    page,
    media_type: str = "image",
    aspect_ratio: Optional[str] = None,
    batch_count: int = 1,
    model_name: Optional[str] = None
) -> bool:
    """
    Унифицированная настройка параметров генерации в обновленном Google Flow (RU/EN).
    Открывает 'Настройки агента', при необходимости отключает подтверждение видео,
    переходит в подраздел 'Изображения по умолчанию' или 'Настройки видео по умолчанию',
    выставляет модель, соотношение сторон, батч и возвращается в чат агента.
    """
    is_video = media_type.lower().strip() == "video"
    print(f"[*] Настройка параметров Google Flow: media_type='{media_type}', ratio={aspect_ratio}, batch={batch_count}, model={model_name}")

    if not aspect_ratio and batch_count <= 1 and not model_name and not is_video:
        return True

    try:
        # 1. Открываем 'Настройки агента', если ещё не открыты
        if not page.locator("button.image-defaults-row, button.video-defaults-row").first.is_visible(timeout=500):
            settings_selectors = [
                "button[aria-label*='Настройки агента' i]",
                "button[aria-label*='Agent settings' i]",
                "flow-base-prompt-box button:has-text('tune')",
                "flow-base-prompt-box button:has(mat-icon:has-text('tune'))",
            ]
            settings_btn = None
            for sel in settings_selectors:
                btn = page.locator(sel).first
                try:
                    if btn.is_visible(timeout=800):
                        settings_btn = btn
                        break
                except Exception:
                    pass

            if not settings_btn:
                print("[-] Предупреждение: Кнопка 'Настройки агента' не найдена.")
                return False

            settings_btn.click(force=True)
            page.wait_for_timeout(800)

        page.locator("button.image-defaults-row, button.video-defaults-row").first.wait_for(state="visible", timeout=6000)

        # 2. Для видео отключаем запрос подтверждения ('Подтверждать перед созданием' -> 'Никогда')
        if is_video:
            confirm_sec = page.locator(".settings-section").filter(has_text=re.compile(r"Подтверждать перед созданием|Confirm before", re.I)).first
            if confirm_sec.is_visible(timeout=800):
                never_btn = confirm_sec.locator("[role='radio']").filter(has_text=re.compile(r"Никогда|Never", re.I)).first
                if never_btn.is_visible(timeout=800) and never_btn.get_attribute("aria-checked") != "true":
                    never_btn.click(force=True)
                    page.wait_for_timeout(300)
                    print("[+] Включен режим генерации видео без подтверждения ('Никогда').")

        # 3. Переходим в подраздел настроек по умолчанию
        row_sel = "button.video-defaults-row" if is_video else "button.image-defaults-row"
        row_btn = page.locator(row_sel).first
        if not row_btn.is_visible(timeout=1500):
            print(f"[-] Предупреждение: Строка '{row_sel}' не найдена в настройках агента.")
            return False

        row_btn.click(force=True)
        page.wait_for_timeout(800)
        page.locator(".settings-section").first.wait_for(state="visible", timeout=5000)

        # 4. Выбор модели (label.radio-option)
        if model_name:
            pattern = _resolve_model_pattern(model_name, is_video=is_video)
            model_opt = page.locator("label.radio-option").filter(has_text=re.compile(pattern, re.I)).first
            if model_opt.is_visible(timeout=1200):
                cls = model_opt.get_attribute("class") or ""
                if "radio-option-selected" not in cls:
                    model_opt.click(force=True)
                    page.wait_for_timeout(300)
                    print(f"[+] Модель '{model_name}' выбрана.")
                else:
                    print(f"[+] Модель '{model_name}' уже активна.")
            else:
                print(f"[!] Модель '{model_name}' не найдена в списке radio-option (используется текущая).")

        # 5. Выбор соотношения сторон
        if aspect_ratio:
            ratio = validate_aspect_ratio(aspect_ratio)
            if ratio:
                ar_menu_btn = page.locator("button.aspect-ratio-menu-trigger").first
                if ar_menu_btn.is_visible(timeout=1000):
                    cur_ar = (ar_menu_btn.get_attribute("aria-label") or ar_menu_btn.inner_text() or "").strip()
                    if not re.search(rf"(?:^|\s){re.escape(ratio)}(?:\s|$)", cur_ar):
                        ar_menu_btn.click(force=True)
                        page.wait_for_timeout(500)
                        menu_items = page.locator(".cdk-overlay-container [role='menuitem'], .cdk-overlay-container button.mat-mdc-menu-item")
                        target_item = menu_items.filter(has_text=re.compile(rf"(?:^|\s){re.escape(ratio)}(?:\s|$)")).first
                        if target_item.is_visible(timeout=1500):
                            target_item.click(force=True)
                            page.wait_for_timeout(400)
                            print(f"[+] Соотношение сторон '{ratio}' выбрано через меню.")
                        else:
                            page.keyboard.press("Escape")
                            raise RuntimeError(f"Соотношение сторон '{ratio}' не найдено в выпадающем меню Google Flow.")
                    else:
                        print(f"[+] Соотношение сторон '{ratio}' уже активно.")
                else:
                    # Для видео используются toggle/radio кнопки (16:9 и 9:16)
                    ar_sec = page.locator(".settings-section").filter(has_text=re.compile(r"Соотношение сторон|Aspect ratio", re.I)).first
                    ratio_toggle = ar_sec.locator("[role='radio']").filter(has_text=ratio).first
                    if ratio_toggle.is_visible(timeout=1200):
                        if ratio_toggle.get_attribute("aria-checked") != "true" and "checked" not in (ratio_toggle.get_attribute("class") or ""):
                            ratio_toggle.click(force=True)
                            page.wait_for_timeout(300)
                        print(f"[+] Соотношение сторон '{ratio}' выбрано.")
                    elif is_video:
                        print(f"[!] Видео в Google Flow поддерживает только 16:9 и 9:16; '{ratio}' пропущено.")
                    else:
                        raise RuntimeError(f"Кнопка соотношения сторон '{ratio}' не найдена в интерфейсе Google Flow.")

        # 6. Выбор множителя батча (x1, x2, x3, x4)
        if batch_count and batch_count in (1, 2, 3, 4):
            target_batch = f"x{batch_count}"
            batch_sec = page.locator(".settings-section").filter(has_text=re.compile(r"Количество результатов|Outputs|Results", re.I)).first
            batch_toggle = batch_sec.locator("[role='radio']").filter(
                has_text=re.compile(rf"^{re.escape(target_batch)}$")
            ).first
            if batch_toggle.is_visible(timeout=1000):
                if batch_toggle.get_attribute("aria-checked") != "true" and "checked" not in (batch_toggle.get_attribute("class") or ""):
                    batch_toggle.click(force=True)
                    page.wait_for_timeout(300)
                    print(f"[+] Множитель батча '{target_batch}' активирован.")

        # 7. Возвращаемся из подраздела в 'Настройки агента' и затем обратно в чат агента
        back_sel = "button[aria-label='Назад'], button[aria-label='Back']"
        back_btn = page.locator(back_sel).last
        if back_btn.is_visible(timeout=1000):
            back_btn.click(force=True)
            page.wait_for_timeout(500)

        if page.locator("button.image-defaults-row").first.is_visible(timeout=1500):
            summary = page.locator(row_sel).first.inner_text().replace("\n", " | ")
            print(f"[+] Активные настройки ({media_type}): {summary}")
            back_btn2 = page.locator(back_sel).last
            if back_btn2.is_visible(timeout=1000):
                back_btn2.click(force=True)
                page.wait_for_timeout(500)

        return True
    except Exception as e:
        print(f"[-] Ошибка в configure_generation_settings: {e}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False

def set_model_family(page, model_name: Optional[str] = None, media_type: str = "image") -> bool:
    """Устанавливает модель в Google Flow."""
    if not model_name:
        return False
    return configure_generation_settings(page, media_type=media_type, model_name=model_name)

def set_aspect_ratio(page, aspect_ratio: Optional[str], media_type: str = "image") -> bool:
    """Устанавливает соотношение сторон в интерфейсе Google Flow (16:9, 9:16, 1:1, 4:3, 3:4)."""
    if not aspect_ratio:
        return False
    return configure_generation_settings(page, media_type=media_type, aspect_ratio=aspect_ratio)

def set_batch_count(page, batch_count: int = 1, media_type: str = "image") -> bool:
    """Устанавливает количество генерируемых вариантов (x1, x2, x3, x4) в Google Flow."""
    if batch_count not in (1, 2, 3, 4):
        batch_count = 1
    return configure_generation_settings(page, media_type=media_type, batch_count=batch_count)

def set_video_audio_mode(page, mute_audio: bool = False) -> bool:
    """
    Управляет звуком видео Veo через меню настроек студии ('Вернуть видео без звука').
    """
    print(f"[*] Настройка аудиорежима видео: mute_audio={mute_audio}")
    try:
        tune_btn = page.locator("button[aria-label='Настройки']").first
        if not tune_btn.is_visible(timeout=1000):
            return False
        tune_btn.click()
        page.wait_for_timeout(500)
        mute_item = page.locator("button:has-text('Вернуть видео без звука'), [role='menuitem']:has-text('Вернуть видео без звука'), [role='switch']:has-text('без звука')").first
        if mute_item.is_visible(timeout=1500):
            is_checked = (
                mute_item.get_attribute("aria-checked") == "true" or
                "checked" in (mute_item.get_attribute("class") or "").lower()
            )
            if is_checked != mute_audio:
                mute_item.click()
                page.wait_for_timeout(300)
                print(f"[+] Переключатель звука Veo обновлен: mute_audio={mute_audio}")
        page.keyboard.press("Escape")
        return True
    except Exception as e:
        print(f"[-] Предупреждение: Не удалось настроить аудиорежим видео ({e})")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False

def attach_reference_image(page, image_path: str) -> bool:
    """
    Прикрепляет изображение-референс в качестве ингредиента в строку запроса Google Flow.
    """
    resolved_path = Path(image_path).resolve()
    if not resolved_path.exists():
        raise FileNotFoundError(f"Файл референсного изображения не найден: {resolved_path}")

    filename = resolved_path.name
    print(f"[*] Прикрепление референса ({filename}): {resolved_path}")

    try:
        # Проверяем, не прикреплен ли уже ингредиент
        chips = page.locator("flow-image-ingredient-chip, flow-base-prompt-box img.chip-image, button.chip-container").all()
        for chip in chips:
            chip_text = chip.inner_text().strip() if hasattr(chip, "inner_text") else ""
            if filename.lower() in chip_text.lower():
                print(f"[+] Референс {filename} уже прикреплен в строке запроса.")
                return True

        # Открываем меню добавления ингредиентов
        add_btn = page.locator("flow-base-prompt-box button:has-text('add'), button[aria-label*='Добавить ингредиенты' i]").first
        if not add_btn.is_visible(timeout=2000):
            add_btn = page.locator("button:has(mat-icon:has-text('add'))").last

        add_btn.click()
        page.wait_for_timeout(800)

        # 1. Проверяем, загружен ли уже ассет с таким именем в проекте
        asset_item = page.locator(f"button.asset-item:has(span.asset-title:has-text('{filename}'))").first
        if asset_item.is_visible(timeout=1500):
            asset_item.click()
            page.wait_for_timeout(600)
            btn_add = page.locator("button:has-text('Добавить в запрос')").first
            if btn_add.is_visible(timeout=2000):
                btn_add.click()
                page.wait_for_timeout(600)
                page.keyboard.press("Escape")
                print(f"[+] Существующий ассет {filename} прикреплен к запросу.")
                return True

        # 2. Если файл еще не загружен — загружаем его через кнопку загрузки в popover
        upload_btn = page.locator("button[aria-label*='Загрузить' i], button:has-text('upload'), button:has(mat-icon:has-text('drive_folder_upload'))").first
        if upload_btn.is_visible(timeout=2000):
            with page.expect_file_chooser(timeout=5000) as fc:
                upload_btn.click()
            fc.value.set_files(str(resolved_path))
            print(f"[+] Файл {filename} передан в диалог загрузки Flow, ожидание обработки...")
            page.wait_for_timeout(3500)

            # Выбираем свежезагруженный ассет
            new_item = page.locator(f"button.asset-item:has(span.asset-title:has-text('{filename}'))").first
            if not new_item.is_visible(timeout=3000):
                new_item = page.locator("button.asset-item").first
            new_item.click()
            page.wait_for_timeout(600)

            btn_add = page.locator("button:has-text('Добавить в запрос')").first
            if btn_add.is_visible(timeout=2000):
                btn_add.click()
                page.wait_for_timeout(600)
                page.keyboard.press("Escape")
                print(f"[+] Файл {filename} успешно загружен и прикреплен к запросу.")
                return True

        page.keyboard.press("Escape")
    except Exception as e:
        print(f"[-] Ошибка прикрепления референса через UI: {e}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    return False

def attach_end_frame(page, image_path: str) -> bool:
    """
    Прикрепляет конечное изображение (end frame) для Veo Frames-to-Video.
    """
    resolved_path = Path(image_path).resolve()
    if not resolved_path.exists():
        raise FileNotFoundError(f"Файл конечного кадра не найден: {resolved_path}")

    print(f"[*] Прикрепление конечного кадра (end frame): {resolved_path}")
    end_frame_selectors = [
        "button[aria-label*='end frame' i]",
        "button[aria-label*='конечный кадр' i]",
        "button[aria-label*='последний кадр' i]",
        "button:has-text('End frame')",
        "button:has-text('Конечный кадр')",
        "[data-testid*='end-frame' i]"
    ]
    for sel in end_frame_selectors:
        btn = page.locator(sel).first
        if btn.is_visible(timeout=800):
            try:
                with page.expect_file_chooser(timeout=3000) as fc_info:
                    btn.click()
                fc_info.value.set_files(str(resolved_path))
                return True
            except Exception:
                pass

    return False

def download_asset_via_browser(page, asset_url: str, dest_file: Path) -> bool:
    """
    Скачивает полноразмерный ассет из Flow напрямую через браузерный fetch.
    Передаются все session cookies, origins и auth-токены Google.
    """
    try:
        b64 = page.evaluate(f'''async () => {{
            const res = await fetch("{asset_url}");
            if (!res.ok) throw new Error("HTTP " + res.status);
            const blob = await res.blob();
            return new Promise((resolve) => {{
                const reader = new FileReader();
                reader.onloadend = () => resolve(reader.result);
                reader.readAsDataURL(blob);
            }});
        }}''')
        if b64 and ',' in b64:
            data = b64.split(',')[1]
            dest_file.write_bytes(base64.b64decode(data))
            return True
    except Exception as e:
        print(f"[-] Ошибка скачивания через браузер: {e}")
    return False

def upscale_image_fast_2k(source_path: Path, dest_path: Path) -> bool:
    """
    Выполняет мгновенный высококачественный 2K апскейл (2048x2048) через Lanczos
    с сохранением микротекстур и адаптивным фильтром резкости (UnsharpMask).
    Занимает 0.05 сек вместо минут CPU-вычислений.
    """
    if not HAS_PIL:
        shutil.copy2(str(source_path), str(dest_path))
        return False

    try:
        im = Image.open(source_path).convert('RGB')
        w, h = im.size

        # Масштабируем с сохранением исходного соотношения сторон (длинная сторона не менее 2048)
        scale = max(2.0, 2048.0 / max(w, h))
        target_w = int(round(w * scale))
        target_h = int(round(h * scale))

        # 1. Lanczos High-Fidelity Resampling
        up = im.resize((target_w, target_h), Image.Resampling.LANCZOS)

        # 2. Subtle edge sharpening to maintain crisp micro-details
        up_sharp = up.filter(ImageFilter.UnsharpMask(radius=1.2, percent=110, threshold=3))

        up_sharp.save(dest_path, quality=98)
        return True
    except Exception as e:
        print(f"[-] Ошибка 2K апскейла через PIL: {e}")
        shutil.copy2(str(source_path), str(dest_path))
        return False

def select_tile_for_editing(page, tile_index: int = -1) -> bool:
    """
    Выбирает ранее сгенерированный тайл для внесения правок / создания вариации.
    """
    tiles = page.locator("flow-media-tile, .thumbnail-image, .read-only-image, [class*='tile']").all()
    if not tiles:
        raise RuntimeError("В проекте Google Flow нет плиток для редактирования.")

    try:
        target_tile = tiles[tile_index]
    except IndexError:
        target_tile = tiles[-1]

    print(f"[*] Выбор плитки для редактирования (индекс: {tile_index})...")
    target_tile.scroll_into_view_if_needed()
    target_tile.hover()

    edit_selectors = [
        "button:has-text('Редактировать')",
        "button:has-text('Edit')",
        "button:has-text('Вариация')",
        "button[aria-label*='edit' i]",
        "button[aria-label*='редактировать' i]",
        "button[aria-label*='вариац' i]"
    ]

    for sel in edit_selectors:
        btn = target_tile.locator(sel).first
        if not btn.is_visible(timeout=400):
            btn = page.locator(sel).first
        if btn.is_visible(timeout=400):
            btn.click()
            print(f"[+] Плитка выбрана через: {sel}")
            return True

    return False

def generate_flow_media(
    prompt: str,
    output_dir: str = None,
    media_type: str = "image",
    reference_image: str = None,
    aspect_ratio: str = None,
    camera_motion: str = None,
    batch_count: int = 1,
    mute_audio: bool = False,
    expand_prompt_flag: bool = False,
    upscale_2k: bool = False,
    edit_tile_index: int = None,
    model_name: Optional[str] = None,
    timeout_sec: int = 90
) -> Dict[str, Any]:
    """
    Основной пайплайн генерации медиа (изображения или видео) в Google Flow.
    """
    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    effective_prompt = expand_prompt(
        base_prompt=prompt,
        media_type=media_type,
        camera_motion=camera_motion,
        aspect_ratio=aspect_ratio
    ) if expand_prompt_flag else prompt.strip()

    print(f"\n[*] Google Flow Generation Pipeline: media_type='{media_type}'")
    print(f"[*] Prompt: {effective_prompt}")

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)

        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            ensure_media_mode(page, media_type=media_type)

            if model_name or aspect_ratio or batch_count > 1 or media_type == "video":
                configure_generation_settings(
                    page,
                    media_type=media_type,
                    aspect_ratio=aspect_ratio,
                    batch_count=batch_count,
                    model_name=model_name
                )

            if media_type == "video" and mute_audio:
                if not set_video_audio_mode(page, mute_audio=mute_audio):
                    if "without audio" not in effective_prompt.lower():
                        effective_prompt = f"{effective_prompt}, without audio, silent video, no sound"

            if edit_tile_index is not None:
                select_tile_for_editing(page, tile_index=edit_tile_index)

            if reference_image:
                attach_reference_image(page, reference_image)

            # Фиксируем существующие изображения на странице до генерации
            before_urls = page.evaluate('''() => {
                return Array.from(document.querySelectorAll('img')).map(i => i.src);
            }''')

            # Ввод промпта в текстовую область ProseMirror
            textbox = page.locator("div.ProseMirror[role='textbox'], div.ProseMirror, [contenteditable='true']").first
            if not textbox.is_visible(timeout=5000):
                raise RuntimeError("Поле ввода ProseMirror не найдено.")

            textbox.click()
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            page.wait_for_timeout(200)
            textbox.fill(effective_prompt)
            page.wait_for_timeout(400)

            # Нажатие кнопки генерации
            submit_selectors = [
                "button[aria-label*='Начать генерацию' i]",
                "button:has(mat-icon:has-text('arrow_forward'))",
                "button[type='submit']",
                "button:has-text('Generate')",
                "button:has-text('Создать')"
            ]
            submit_btn = None
            for sel in submit_selectors:
                btn = page.locator(sel).last
                if btn.is_visible(timeout=500) and not btn.is_disabled():
                    submit_btn = btn
                    break

            if not submit_btn:
                raise RuntimeError("Кнопка запуска генерации недоступна.")

            submit_btn.click()
            print("[*] Запрос отправлен в Google Flow, ожидание генерации...")

            elapsed = 0
            poll_interval = 2000
            new_assets = []

            while elapsed < (timeout_sec * 1000):
                page.wait_for_timeout(poll_interval)
                elapsed += poll_interval

                after_imgs = page.evaluate('''() => {
                    return Array.from(document.querySelectorAll('img')).map(i => ({
                        src: i.src,
                        w: i.naturalWidth,
                        h: i.naturalHeight
                    }));
                }''')

                # Ищем новые изображения (приоритет полноразмерным flow-content.google)
                full_res_diff = [
                    im['src'] for im in after_imgs
                    if im['src'] not in before_urls and 'flow-content.google/image' in im['src']
                ]
                if full_res_diff:
                    new_assets = full_res_diff
                    if len(new_assets) >= batch_count or elapsed >= (timeout_sec * 800):
                        print(f"\n[+] Обнаружен полноразмерный ассет ({len(new_assets)} шт.)!")
                        break

                # Запасной вариант: /asb/ ассеты
                asb_diff = [
                    im['src'] for im in after_imgs
                    if im['src'] not in before_urls and '/asb/' in im['src']
                ]
                if asb_diff:
                    new_assets = asb_diff
                    if len(new_assets) >= batch_count or elapsed >= (timeout_sec * 800):
                        print(f"\n[+] Обнаружен новый ассет Flow ({len(new_assets)} шт.)!")
                        break

                sys.stdout.write(".")
                sys.stdout.flush()

            if not new_assets:
                raise TimeoutError(f"Ассеты не были сгенерированы в течение {timeout_sec} сек.")

            saved_files = []
            timestamp = int(time.time())

            for idx, asset_url in enumerate(new_assets, 1):
                is_video = "video" in asset_url or media_type == "video"
                ext = ".mp4" if is_video else ".png"

                # Базовый файл оригинального разрешения Flow (1024x1024)
                base_dest = out_path / f"flow_{timestamp}_{idx}{ext}"
                ok = download_asset_via_browser(page, asset_url, base_dest)
                if ok and base_dest.exists() and base_dest.stat().st_size > 0:
                    saved_files.append(str(base_dest))
                    file_res = None
                    if HAS_PIL and not is_video:
                        try:
                            with Image.open(base_dest) as img:
                                file_res = f"{img.width}x{img.height}"
                                print(f"[SAVED] {base_dest} ({base_dest.stat().st_size} bytes, resolution: {file_res}, ratio: {img.width/img.height:.2f})")
                        except Exception:
                            print(f"[SAVED] {base_dest} ({base_dest.stat().st_size} bytes)")
                    else:
                        print(f"[SAVED] {base_dest} ({base_dest.stat().st_size} bytes)")

                    # Если запрошен 2K апскейл — создаем 2048x2048 версию мгновенно через Lanczos
                    if upscale_2k and not is_video:
                        dest_2k = out_path / f"flow_2k_{timestamp}_{idx}{ext}"
                        if upscale_image_fast_2k(base_dest, dest_2k):
                            saved_files.append(str(dest_2k))
                            res_2k = "2K"
                            if HAS_PIL:
                                try:
                                    with Image.open(dest_2k) as img2k:
                                        res_2k = f"{img2k.width}x{img2k.height}"
                                except Exception:
                                    pass
                            print(f"[SAVED 2K] {dest_2k} ({res_2k})")

            return {
                "success": len(saved_files) > 0,
                "mode": "headless" if is_headless else "cdp",
                "media_type": media_type,
                "model_name": model_name,
                "prompt": effective_prompt,
                "original_prompt": prompt,
                "reference_image": reference_image,
                "aspect_ratio": aspect_ratio,
                "resolution": file_res if not is_video else None,
                "camera_motion": camera_motion,
                "batch_count": batch_count,
                "mute_audio": mute_audio,
                "upscale_2k": upscale_2k,
                "files": saved_files,
                "count": len(saved_files)
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def generate_frames_to_video(
    start_frame: str,
    end_frame: str,
    prompt: str = "",
    aspect_ratio: str = None,
    output_dir: str = None,
    timeout_sec: int = 180
) -> Dict[str, Any]:
    """
    Генерирует видео через Veo с анимацией между начальным и конечным изображением (Frames to Video).
    """
    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)

        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            ensure_media_mode(page, media_type="video")
            if aspect_ratio:
                set_aspect_ratio(page, aspect_ratio=aspect_ratio, media_type="video")

            attach_reference_image(page, start_frame)
            attach_end_frame(page, end_frame)

            before_videos = page.evaluate('''() => {
                return Array.from(document.querySelectorAll('video')).map(v => v.src);
            }''')

            effective_prompt = prompt.strip() if prompt.strip() else "Smooth cinematic transition between start and end frames"

            textbox = page.locator("div.ProseMirror[role='textbox'], div.ProseMirror, [contenteditable='true']").first
            if textbox.is_visible(timeout=5000):
                textbox.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                textbox.fill(effective_prompt)

            submit_btn = page.locator("button[aria-label*='Начать генерацию' i], button:has(mat-icon:has-text('arrow_forward'))").last
            if submit_btn.is_visible(timeout=2000) and not submit_btn.is_disabled():
                submit_btn.click()

            elapsed = 0
            poll_interval = 3000
            new_assets = []
            while elapsed < (timeout_sec * 1000):
                page.wait_for_timeout(poll_interval)
                elapsed += poll_interval
                after_videos = page.evaluate('''() => {
                    return Array.from(document.querySelectorAll('video')).map(v => v.src);
                }''')
                diff = [v for v in after_videos if v not in before_videos and v]
                if diff:
                    new_assets = diff
                    break

            if not new_assets:
                raise TimeoutError(f"Frames-to-Video не было сгенерировано за {timeout_sec} сек.")

            saved_files = []
            timestamp = int(time.time())
            for idx, asset_url in enumerate(new_assets, 1):
                dest_file = out_path / f"flow_f2v_{timestamp}_{idx}.mp4"
                ok = download_asset_via_browser(page, asset_url, dest_file)
                if ok and dest_file.exists():
                    saved_files.append(str(dest_file))

            return {
                "success": len(saved_files) > 0,
                "mode": "headless" if is_headless else "cdp",
                "action": "frames_to_video",
                "start_frame": start_frame,
                "end_frame": end_frame,
                "prompt": effective_prompt,
                "files": saved_files,
                "count": len(saved_files)
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def extend_flow_video(
    tile_index: int = -1,
    prompt: str = "",
    output_dir: str = None,
    timeout_sec: int = 180
) -> Dict[str, Any]:
    """
    Продлевает ранее сгенерированное видео в Google Flow на 5-8 секунд.
    """
    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)

        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            tiles = page.locator("flow-media-tile, video, [class*='tile']").all()
            if not tiles:
                raise RuntimeError("В проекте нет видео для продления.")

            try:
                target_tile = tiles[tile_index]
            except IndexError:
                target_tile = tiles[-1]

            target_tile.scroll_into_view_if_needed()
            target_tile.hover()

            extend_selectors = [
                "button[aria-label*='extend' i]",
                "button[aria-label*='продлить' i]",
                "button:has-text('Extend')",
                "button:has-text('Продлить')",
            ]

            extend_btn = None
            for sel in extend_selectors:
                btn = target_tile.locator(sel).first
                if not btn.is_visible(timeout=400):
                    btn = page.locator(sel).first
                if btn.is_visible(timeout=400):
                    extend_btn = btn
                    break

            if not extend_btn:
                raise RuntimeError("Кнопка 'Extend / Продлить' не найдена для выбранного видео.")

            extend_btn.click()

            if prompt.strip():
                textbox = page.locator("div.ProseMirror[role='textbox'], div.ProseMirror, [contenteditable='true']").first
                if textbox.is_visible(timeout=3000):
                    textbox.click()
                    textbox.fill(prompt)

            submit_btn = page.locator("button[aria-label*='Начать генерацию' i], button:has(mat-icon:has-text('arrow_forward'))").last
            if submit_btn.is_visible(timeout=2000) and not submit_btn.is_disabled():
                submit_btn.click()

            before_videos = page.evaluate('''() => {
                return Array.from(document.querySelectorAll('video')).map(v => v.src);
            }''')

            elapsed = 0
            poll_interval = 3000
            new_assets = []
            while elapsed < (timeout_sec * 1000):
                page.wait_for_timeout(poll_interval)
                elapsed += poll_interval
                after_videos = page.evaluate('''() => {
                    return Array.from(document.querySelectorAll('video')).map(v => v.src);
                }''')
                diff = [v for v in after_videos if v not in before_videos and v]
                if diff:
                    new_assets = diff
                    break

            if not new_assets:
                raise TimeoutError(f"Продленное видео не было сгенерировано за {timeout_sec} сек.")

            saved_files = []
            timestamp = int(time.time())
            for idx, asset_url in enumerate(new_assets, 1):
                dest_file = out_path / f"flow_extended_{timestamp}_{idx}.mp4"
                ok = download_asset_via_browser(page, asset_url, dest_file)
                if ok and dest_file.exists():
                    saved_files.append(str(dest_file))

            return {
                "success": len(saved_files) > 0,
                "mode": "headless" if is_headless else "cdp",
                "action": "video_extend",
                "tile_index": tile_index,
                "prompt": prompt,
                "files": saved_files,
                "count": len(saved_files)
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def upscale_flow_image(
    tile_index: int = -1,
    output_dir: str = None,
    timeout_sec: int = 90
) -> Dict[str, Any]:
    """
    Масштабирует выбранное изображение из Google Flow до 2K (2048x2048).
    Скачивает полноразмерный исходник из Flow и применяет мгновенный Lanczos-апскейл.
    """
    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)

        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            # Собираем все изображения на странице
            imgs = page.evaluate('''() => {
                return Array.from(document.querySelectorAll('img'))
                    .filter(i => i.src.includes('flow-content.google') || i.src.includes('/asb/'))
                    .map(i => i.src);
            }''')

            if not imgs:
                raise RuntimeError("В проекте Google Flow нет доступных изображений для апскейла.")

            try:
                target_url = imgs[tile_index]
            except IndexError:
                target_url = imgs[-1]

            timestamp = int(time.time())
            temp_file = out_path / f"flow_source_{timestamp}.png"
            dest_file = out_path / f"flow_2k_{timestamp}.png"

            ok = download_asset_via_browser(page, target_url, temp_file)
            if not ok or not temp_file.exists():
                raise RuntimeError("Не удалось скачать исходное изображение из Google Flow.")

            # Мгновенный 2K апскейл
            upscale_image_fast_2k(temp_file, dest_file)

            # Удаляем временный файл источника, если целевой 2K готов
            if dest_file.exists() and dest_file.stat().st_size > 0:
                try:
                    temp_file.unlink()
                except Exception:
                    pass

            return {
                "success": True,
                "mode": "headless" if is_headless else "cdp",
                "action": "upscale_2k",
                "tile_index": tile_index,
                "files": [str(dest_file)],
                "count": 1
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def _open_tile_in_editor(page, tile_index: int = -1) -> None:
    """Открывает указанную плитку изображения в редакторе Google Flow (flow-image-stage-editor)."""
    tiles = page.locator("div.image-container.clickable, [aria-label*='редакторе' i], [aria-label*='editor' i]").all()
    if not tiles:
        raise RuntimeError("В проекте Google Flow нет кликабельных плиток изображений для открытия в редакторе.")

    try:
        target_tile = tiles[tile_index]
    except IndexError:
        target_tile = tiles[-1]

    target_tile.scroll_into_view_if_needed()
    target_tile.click(force=True)
    page.locator("flow-image-stage-editor").first.wait_for(state="visible", timeout=15000)


def list_flow_layers(tile_index: int = -1, timeout_sec: int = 15) -> Dict[str, Any]:
    """
    Открывает изображение в редакторе Google Flow и возвращает список автоматически
    определённых сегментов/слоёв (без расхода квот генерации).
    """
    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)
        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            _open_tile_in_editor(page, tile_index=tile_index)

            try:
                page.locator("button.segment-box").first.wait_for(state="visible", timeout=timeout_sec * 1000)
            except Exception:
                pass

            layers = page.evaluate("""() => {
                return Array.from(document.querySelectorAll('button.segment-box'))
                    .map(b => (b.getAttribute('aria-label') || '').trim())
                    .filter(Boolean);
            }""")

            return {
                "success": True,
                "mode": "headless" if is_headless else "cdp",
                "tile_index": tile_index,
                "editor_url": page.url,
                "layers": layers,
                "count": len(layers),
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()


def edit_flow_image(
    prompt: str,
    tile_index: int = -1,
    reference_image: str = None,
    aspect_ratio: str = None,
    upscale_2k: bool = False,
    output_dir: str = None,
    model_name: str = "nano_banana_3",
    layer: Optional[str] = None,
    edit_mode: str = "edit",
    timeout_sec: int = 90
) -> Dict[str, Any]:
    """
    Вносит правки в существующее изображение через редактор Google Flow (включая
    редактирование по сегментам/слоям: 'edit', 'extract', 'color', 'delete')
    или генерирует вариацию по референсу.
    """
    if reference_image and not layer:
        return generate_flow_media(
            prompt=prompt,
            output_dir=output_dir,
            media_type="image",
            reference_image=reference_image,
            aspect_ratio=aspect_ratio,
            upscale_2k=upscale_2k,
            edit_tile_index=None,
            model_name=model_name,
            timeout_sec=timeout_sec
        )

    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)
        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            _open_tile_in_editor(page, tile_index=tile_index)

            detected_layers: List[str] = []
            try:
                page.locator("button.segment-box").first.wait_for(state="visible", timeout=10000)
                detected_layers = page.evaluate("""() => {
                    return Array.from(document.querySelectorAll('button.segment-box'))
                        .map(b => (b.getAttribute('aria-label') || '').trim())
                        .filter(Boolean);
                }""")
            except Exception:
                pass

            before_urls = page.evaluate("() => Array.from(document.querySelectorAll('img')).map(i => i.src)")

            if layer:
                boxes = page.locator("button.segment-box").all()
                target_box = None
                target_lower = layer.strip().lower()
                for b in boxes:
                    lbl = (b.get_attribute("aria-label") or "").strip()
                    if lbl.lower() == target_lower:
                        target_box = b
                        break
                if not target_box:
                    for b in boxes:
                        lbl = (b.get_attribute("aria-label") or "").strip()
                        if target_lower in lbl.lower():
                            target_box = b
                            break
                if not target_box:
                    raise RuntimeError(
                        f"Слой/сегмент '{layer}' не найден. Доступные слои: {detected_layers}"
                    )

                selected_label = target_box.get_attribute("aria-label")
                target_box.click(force=True)
                page.wait_for_timeout(800)
                print(f"[+] Выбран слой/сегмент: '{selected_label}'")

                mode_key = (edit_mode or "edit").strip().lower()
                mode_selectors = {
                    "edit": "button[aria-label='Изменить'], button[aria-label='Edit']",
                    "extract": "button[aria-label='Извлечь'], button[aria-label='Extract']",
                    "color": "button[aria-label='Цвет'], button[aria-label='Color']",
                    "delete": "button[aria-label='Удалить'], button[aria-label='Delete']",
                }
                mode_sel = mode_selectors.get(mode_key, mode_selectors["edit"])
                mode_btn = page.locator(mode_sel).first
                if mode_btn.is_visible(timeout=2000):
                    mode_btn.click(force=True)
                    page.wait_for_timeout(600)
                    print(f"[+] Активирован режим слоя: '{mode_key}'")
            else:
                edit_pill = page.locator("button.stage-action-pill:has-text('Изменить'), button.stage-action-pill:has-text('Edit')").first
                if edit_pill.is_visible(timeout=3000):
                    edit_pill.click(force=True)
                    page.wait_for_timeout(800)

            textbox = page.locator("div.ProseMirror[role='textbox'], div.ProseMirror").first
            if prompt and textbox.is_visible(timeout=2500):
                textbox.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.wait_for_timeout(200)
                textbox.fill(prompt.strip())
                page.wait_for_timeout(400)

            submit_btn = page.locator("button[aria-label*='Начать генерацию' i], button:has(mat-icon:has-text('arrow_forward'))").last
            if submit_btn.is_visible(timeout=1500) and not submit_btn.is_disabled():
                submit_btn.click()
                print("[*] Запрос редактирования отправлен в Google Flow...")

            elapsed = 0
            poll_interval = 2000
            new_assets = []
            while elapsed < (timeout_sec * 1000):
                page.wait_for_timeout(poll_interval)
                elapsed += poll_interval
                after_imgs = page.evaluate("() => Array.from(document.querySelectorAll('img')).map(i => i.src)")
                diff = [
                    src for src in after_imgs
                    if src not in before_urls and ("flow-content.google" in src or "/asb/" in src)
                ]
                if diff:
                    new_assets = diff
                    break
                sys.stdout.write(".")
                sys.stdout.flush()

            if not new_assets:
                raise TimeoutError(f"Редактирование не завершилось за {timeout_sec} сек.")

            saved_files = []
            timestamp = int(time.time())
            for idx, asset_url in enumerate(new_assets[:1], 1):
                dest = out_path / f"flow_edit_{timestamp}_{idx}.png"
                if download_asset_via_browser(page, asset_url, dest) and dest.exists() and dest.stat().st_size > 0:
                    saved_files.append(str(dest))
                    if upscale_2k:
                        dest_2k = out_path / f"flow_edit_2k_{timestamp}_{idx}.png"
                        if upscale_image_fast_2k(dest, dest_2k):
                            saved_files.append(str(dest_2k))

            return {
                "success": len(saved_files) > 0,
                "mode": "headless" if is_headless else "cdp",
                "action": "edit_image",
                "tile_index": tile_index,
                "layer": layer,
                "edit_mode": edit_mode if layer else "edit",
                "detected_layers": detected_layers,
                "prompt": prompt,
                "files": saved_files,
                "count": len(saved_files),
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def finalize_asset(
    target_path: str,
    source_file: Optional[str] = None,
    tile_index: int = -1,
    upscale_2k: bool = True,
    timeout_sec: int = 90
) -> Dict[str, Any]:
    """
    Финализирует выбранный медиа-ассет (Шаг 3 Staging Pipeline):
    1. Если запрошен upscale_2k для изображения — выполняет быстрый 2K-апскейл.
    2. Атомарно перемещает / сохраняет файл в проектную папку target_path.
    3. Защищен от SameFileError при перезаписи по тому же пути.
    4. Возвращает готовые ссылки (абсолютный путь, относительный путь и markdown).
    """
    resolved_target = Path(target_path).resolve()
    resolved_target.parent.mkdir(parents=True, exist_ok=True)

    is_video = resolved_target.suffix.lower() in [".mp4", ".webm", ".mov"] or (source_file and Path(source_file).suffix.lower() in [".mp4", ".webm"])
    is_2k_applied = False
    chosen_source = None

    # Сценарий 1: Если указан source_file и запрошен 2K
    if source_file and Path(source_file).exists():
        src_path = Path(source_file).resolve()
        if upscale_2k and not is_video:
            if upscale_image_fast_2k(src_path, resolved_target):
                chosen_source = resolved_target
                is_2k_applied = True
        else:
            if resolved_target != src_path:
                shutil.copy2(str(src_path), str(resolved_target))
            chosen_source = resolved_target

    # Сценарий 2: Если source_file не указан, но указан tile_index для Flow
    elif tile_index is not None and not is_video:
        try:
            with tempfile.TemporaryDirectory() as tmp_upscale_dir:
                upscale_res = upscale_flow_image(
                    tile_index=tile_index,
                    output_dir=tmp_upscale_dir,
                    timeout_sec=timeout_sec
                )
                if upscale_res.get("success") and upscale_res.get("files"):
                    tmp_file = Path(upscale_res["files"][0])
                    if tmp_file.exists():
                        shutil.copy2(str(tmp_file), str(resolved_target))
                        chosen_source = resolved_target
                        is_2k_applied = True
        except Exception as e:
            print(f"[-] Апскейл тайла Flow не удался ({e})")

    if not chosen_source and not resolved_target.exists():
        raise FileNotFoundError(
            f"Не удалось найти источник медиа для финализации (source_file={source_file}, tile_index={tile_index})."
        )

    if not resolved_target.exists() or resolved_target.stat().st_size == 0:
        raise IOError(f"Ошибка сохранения файла по пути: {resolved_target}")

    try:
        relative_path = str(resolved_target.relative_to(Path.cwd())).replace("\\", "/")
    except ValueError:
        relative_path = str(resolved_target.name)

    normalized_uri = resolved_target.as_posix()
    markdown_link = f"![{resolved_target.name}](file:///{normalized_uri})"

    return {
        "success": True,
        "target_path": str(resolved_target),
        "relative_path": relative_path,
        "markdown_link": markdown_link,
        "is_2k": is_2k_applied,
        "file_size_bytes": resolved_target.stat().st_size,
        "media_type": "video" if is_video else "image",
        "message": f"Ассет успешно финализирован в {resolved_target}"
    }

def regenerate_flow_tile(
    tile_index: int = -1,
    output_dir: Optional[str] = None,
    timeout_sec: int = 90
) -> Dict[str, Any]:
    """
    Перезапускает генерацию существующей плитки на холсте Google Flow ('Сгенерировать повторно').
    """
    out_path = Path(output_dir).resolve() if output_dir else Path.cwd() / "outputs"
    out_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)
        try:
            page = get_or_create_page(context)
            if not ensure_in_project(page):
                raise RuntimeError("Не удалось открыть проектную область Google Flow.")

            before_urls = page.evaluate('''() => {
                return Array.from(document.querySelectorAll('img')).map(i => i.src);
            }''')

            regen_buttons = page.locator("button[aria-label='Сгенерировать повторно']").all()
            if not regen_buttons:
                raise RuntimeError("Кнопки 'Сгенерировать повторно' не найдены на холсте.")

            idx = len(regen_buttons) - 1 if tile_index < 0 else min(tile_index, len(regen_buttons) - 1)
            target_btn = regen_buttons[idx]
            target_btn.click()
            print(f"[*] Запущен повтор генерации плитки {idx}...")

            elapsed = 0
            poll_interval = 2000
            new_assets = []
            while elapsed < (timeout_sec * 1000):
                page.wait_for_timeout(poll_interval)
                elapsed += poll_interval
                after_imgs = page.evaluate('''() => {
                    return Array.from(document.querySelectorAll('img')).map(i => i.src);
                }''')
                diff = [src for src in after_imgs if src not in before_urls and ('flow-content.google' in src or '/asb/' in src)]
                if diff:
                    new_assets = diff
                    break
                sys.stdout.write(".")
                sys.stdout.flush()

            if not new_assets:
                raise TimeoutError(f"Повторная генерация не завершилась за {timeout_sec} сек.")

            saved_files = []
            timestamp = int(time.time())
            for i, asset_url in enumerate(new_assets, 1):
                dest = out_path / f"flow_regen_{timestamp}_{i}.png"
                if download_asset_via_browser(page, asset_url, dest):
                    saved_files.append(str(dest))

            return {
                "success": len(saved_files) > 0,
                "files": saved_files,
                "tile_index": idx,
                "markdown_embed": f"![regen]({Path(saved_files[0]).as_uri()})" if saved_files else ""
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def list_flow_projects() -> List[Dict[str, Any]]:
    """
    Получает список существующих проектов пользователя в Google Flow.
    """
    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(FLOW_URL, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            _open_projects_tab(page)

            projects = page.evaluate('''() => {
                const links = Array.from(document.querySelectorAll('a[href*="/project/"]'));
                const seen = new Set();
                const result = [];
                for (const a of links) {
                    const href = a.getAttribute('href') || '';
                    const match = href.match(/\\/project\\/([a-zA-Z0-9_-]+)/);
                    if (match && !seen.has(match[1])) {
                        seen.add(match[1]);
                        const card = a.closest('.project-card, mat-card, div') || a;
                        const titleEl = card.querySelector('h2, h3, .project-title, .title') || a;
                        const title = (titleEl.innerText || a.getAttribute('aria-label') || 'Без названия').trim();
                        result.push({
                            id: match[1],
                            title: title,
                            url: 'https://flow.google.com' + href
                        });
                    }
                }
                return result;
            }''')
            return projects
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()

def create_flow_project(name: str = "") -> Dict[str, Any]:
    """
    Создает новый изолированный проект в Google Flow и возвращает его ID и URL.
    """
    with sync_playwright() as p:
        context, browser, is_headless = get_flow_context(p)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(FLOW_URL, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            _open_projects_tab(page)

            new_btn = page.locator("button:has-text('Новый проект'), button:has-text('New project'), [aria-label*='Новый проект' i], [aria-label*='New project' i], button.new-project-btn").first
            if not new_btn.is_visible(timeout=3000):
                raise RuntimeError("Кнопка 'Новый проект' не найдена на главной странице Flow.")

            new_btn.click()
            page.wait_for_url("**/project/**", timeout=12000)
            page.wait_for_timeout(2000)

            url = page.url
            proj_id = url.split("/project/")[-1].split("?")[0].split("/")[0]

            if name:
                try:
                    title_input = page.locator("input.project-name-input, [aria-label*='Название проекта' i]").first
                    if title_input.is_visible(timeout=1500):
                        title_input.click()
                        page.keyboard.press("Control+A")
                        title_input.fill(name)
                        page.keyboard.press("Enter")
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            return {
                "success": True,
                "project_id": proj_id,
                "url": url,
                "name": name if name else "Новый проект"
            }
        finally:
            if context and not is_cdp_available():
                context.close()
            if browser:
                browser.close()
