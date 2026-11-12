"""OSA trace reads and the shared spectrum plot."""

import csv
import statistics
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from benes.gui.theme import PLOT_MIN_SIZE, WDM_MARKER_GID
from benes.hardware import osa
from benes.hardware.osa_output_switch import fiber_number
from benes.measurements.osa_reading import osa_reader, trim_spectrum
from benes.measurements.spectrum_export import write_spectra


class SpectraMixin:
    """Mixed into ``BenesApp``; relies on the state it sets up."""

    def osa_connection(self):
        """Return OSA connection settings after validating the visible fields."""
        host = self.osa_host_var.get().strip()
        try:
            port = int(self.osa_port_var.get())
        except ValueError as error:
            raise ValueError("Enter an OSA port from 1 to 65535") from error
        if not host or not 1 <= port <= 65535:
            raise ValueError("Enter a valid OSA host and port in Hardware")
        return host, port

    def request_idle_osa_continuous(self, delay_ms=400):
        """Schedule an idle OSA check and header refresh, with offline backoff."""
        if (self.detection_method_var.get() != "OSA" or self._osa_continuous_pending
                or self._osa_continuous_busy):
            return
        self._osa_continuous_pending = True
        retry_ms = max(0, int((getattr(self, "_osa_idle_retry_at", 0) - time.monotonic()) * 1000))
        self.after(max(delay_ms, retry_ms), self.ensure_idle_osa_continuous)

    def ensure_idle_osa_continuous(self):
        """Keep the idle OSA sweeping and sample its verified physical output."""
        self._osa_continuous_pending = False
        if self.detection_method_var.get() != "OSA" or self._osa_continuous_busy:
            return
        if (self.measurement_busy() or getattr(self, "_connecting_devices", False)
                or self.osa_button.instate(["disabled"])):
            self.request_idle_osa_continuous(2000)
            return
        try:
            host, port = self.osa_connection()
        except ValueError:
            return
        switch = self.osa_output_switch
        output = switch.routed_output if switch.connected else None
        serial = self._osa_output_route_serial
        identity = (serial, output)
        fresh_sweeps = 0 if identity == getattr(self, "_osa_idle_sample_identity", None) else 2
        self._osa_continuous_busy = True
        self.set_osa_reading(True)

        def worker():
            settings = sample = error = None
            try:
                with osa.OSASession(host, port) as session:
                    settings = osa.ensure_continuous_acquisition(session)
                    if output is not None:
                        sample = trim_spectrum(osa.read_current_spectrum(session, fresh_sweeps=fresh_sweeps))
            except Exception as failure:
                error = str(failure) or type(failure).__name__
            self.after(0, lambda: self.finish_idle_osa_continuous(settings, error, sample, output, serial))

        threading.Thread(target=worker, daemon=True).start()

    def finish_idle_osa_continuous(self, settings, error, sample=None, output=None, serial=None):
        self._osa_continuous_busy = False
        self.set_osa_reading(False)
        switch = self.osa_output_switch
        if error:
            self._osa_idle_retry_at = time.monotonic() + 15
            self.osa_connected = False
            self.osa_settings_status_var.set(f"OSA continuous acquisition unavailable: {error}")
        else:
            self._osa_idle_retry_at = 0
            was_connected = self.osa_connected
            self.osa_connected = True
            if not was_connected or settings != getattr(self, "_osa_idle_settings", None):
                self.show_osa_settings(settings, "OSA ready for continuous acquisition")
            self._osa_idle_settings = settings
            if (sample is not None and serial == self._osa_output_route_serial
                    and switch.connected and switch.routed_output == output):
                self.record_osa_sampled_powers(*sample, output)
                self._osa_idle_sample_identity = (serial, output)
        self.refresh_global_detector_status()
        if (error or (switch.connected and switch.routed_output is not None)
                or serial != self._osa_output_route_serial):
            self.request_idle_osa_continuous(2000)

    def osa_reader(self):
        """``read(output=None, on_sweep=None)`` as every measurement takes an OSA reading.

        Two fresh sweeps, then the shared sweeps per reading averaged (``osa_reading``).
        Call on the Tk thread: it validates connection fields and saves a changed sweep count.
        """
        host, port = self.osa_connection()
        sweeps = self.wdm_plan.set_osa_sweeps(self.osa_sweeps_var.get())
        acquire = osa_reader(host, port, sweeps)

        def read(output=None, on_sweep=None):
            switch = self.osa_output_switch
            sampled_output = output if output is not None else (switch.routed_output if switch.connected else None)
            serial = self._osa_output_route_serial
            result = acquire(output, on_sweep=on_sweep)
            # Header updates are best effort; they must not change a measurement's
            # return value or hide its acquisition errors. Never read Tk vars here.
            try:
                sampled_output = int(sampled_output)
                if 1 <= sampled_output <= 6:
                    wave, power = trim_spectrum(tuple(list(values) for values in result))

                    def record_sample(w=wave, p=power, o=sampled_output):
                        if serial != self._osa_output_route_serial:
                            return
                        if output is None and (not switch.connected or switch.routed_output != o):
                            return
                        self.record_osa_sampled_powers(w, p, o)

                    self.after(0, record_sample)
            except Exception:
                pass
            return result

        return read

    def set_osa_reading(self, reading: bool):
        state = "disabled" if reading else "normal"
        self.osa_button.configure(state=state)
        self.osa_port_read_button.configure(state=state)
        self.osa_all_outputs_button.configure(state=state)
        self.osa_live_button.configure(state=state)
        for button in self.osa_settings_buttons:
            button.configure(state=state)

    def run_osa_task(self, job, done, action):
        """``job()`` on a worker with every OSA button disabled, then ``done(result)`` on the Tk thread."""
        if self.measurement_busy() or self.osa_button.instate(["disabled"]):
            messagebox.showerror("OSA busy", "Wait for the current OSA read or measurement to finish", parent=self)
            return
        self.set_osa_reading(True)
        self.osa_settings_status_var.set(f"{action}...")

        def worker():
            try:
                result = job()
            except Exception as error:
                message = str(error) or type(error).__name__
                self.after(0, lambda: (self.set_osa_reading(False),
                                       self.osa_settings_status_var.set(f"{action} failed: {message}"),
                                       self.request_idle_osa_continuous()))
            else:
                self.after(0, lambda: (self.set_osa_reading(False), done(result),
                                       self.request_idle_osa_continuous()))

        threading.Thread(target=worker, daemon=True).start()

    def show_osa_settings(self, settings, verb):
        self.osa_mode_var.set(settings.mode)
        self.osa_resolution_var.set(settings.resolution)
        self.osa_sensitivity_var.set(settings.sensitivity)
        self.osa_averaging_var.set(settings.averaging)
        self.osa_start_nm_var.set(f"{settings.start_nm:.2f}")
        self.osa_end_nm_var.set(f"{settings.end_nm:.2f}")
        manual = "" if settings.range_preset == osa.MANUAL_RANGE else (
            f" The OSA uses the {settings.range_preset} range preset, not this manual range; Apply switches to it.")
        self.osa_settings_status_var.set(f"{verb}: {settings.points} trace points.{manual}")

    def read_osa_settings(self):
        try:
            host, port = self.osa_connection()
        except ValueError as error:
            messagebox.showerror("OSA settings", str(error), parent=self)
            return

        def job():
            with osa.OSASession(host, port) as session:
                return osa.read_settings(session)

        self.run_osa_task(job, lambda settings: self.show_osa_settings(settings, "Read from the OSA"),
                          "Reading the OSA settings")

    def apply_osa_settings(self):
        try:
            host, port = self.osa_connection()
            values = osa.validate_settings(
                self.osa_mode_var.get(), self.osa_resolution_var.get(), self.osa_sensitivity_var.get(),
                self.osa_averaging_var.get(), self.osa_start_nm_var.get(), self.osa_end_nm_var.get())
        except ValueError as error:
            messagebox.showerror("OSA settings", str(error), parent=self)
            return

        def job():
            with osa.OSASession(host, port) as session:
                return osa.apply_settings(session, *values)

        self.run_osa_task(job, lambda settings: self.show_osa_settings(settings, "Applied and read back"),
                          "Applying the OSA settings")

    def time_osa_reading(self, readings=3):
        """Time whole routed OSA readings with the same automatic bench setup as scans."""
        try:
            read = self.osa_reader()
            self.require_osa_lasers()
            self.require_jdsu()
            output = int(self.osa_switch_output_var.get())
            self.osa_output_switch.channel_for(output)
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("OSA timing", str(error), parent=self)
            return

        def job():
            times = []
            started_lasers = False
            try:
                self.light_osa_lasers()
                started_lasers = True
                self.osa_output_switch.select_output(output)
                for _ in range(readings):
                    started = time.monotonic()
                    wave, _ = read(output)
                    times.append(time.monotonic() - started)
            finally:
                if started_lasers:
                    self.finish_osa_lasers()
            return times, len(wave)

        def timed_job():
            try:
                return job()
            except Exception:
                self.after(0, lambda: self.claim_osa_lasers(False))
                raise

        def done(result):
            times, points = result
            self.osa_settings_status_var.set(
                f"{statistics.mean(times):.1f} s per reading (range {min(times):.1f}–{max(times):.1f} s over "
                f"{len(times)}, {self.wdm_plan.settings['osa_sweeps']} sweep(s) each, {points} points).")

        self.claim_osa_lasers(True)

        def finish(result):
            self.claim_osa_lasers(False)
            done(result)

        self.run_osa_task(timed_job, finish, f"Timing {readings} OSA readings")

    def osa_trace_name(self, output):
        """Identify the current routed input as well as the sampled output/fiber."""
        mapping = self.network.mapping()
        input_port = mapping.index(output - 1) + 1
        return f"In {input_port} → Out {output} · Fiber {fiber_number(output)}"

    def start_osa_read(self, output=None):
        """Legacy single-trace entry point using the same automatic bench setup."""
        try:
            read = self.osa_reader()
            self.require_osa_lasers()
            self.require_jdsu()
            output = int(self.osa_switch_output_var.get() if output is None else output)
            self.osa_output_switch.channel_for(output)
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("OSA read unavailable", str(error), parent=self)
            return
        self.set_osa_reading(True)
        self.claim_osa_lasers(True)
        self.begin_activity("osa_read", f"Reading OSA {'output ' + str(output) if output is not None else 'trace'}...")

        def acquire():
            lasers_started = False
            try:
                self.light_osa_lasers()
                lasers_started = True
                self.osa_output_switch.select_output(output)
                data = read(output)
            except Exception as error:
                self.after(0, lambda error=error: self.osa_failed(str(error)))
            else:
                self.after(0, lambda: self.finish_osa_read(data, output))
            finally:
                if lasers_started:
                    try:
                        self.finish_osa_lasers()
                    except Exception:
                        pass

        threading.Thread(target=acquire, daemon=True).start()

    def finish_osa_read(self, data, output):
        self.claim_osa_lasers(False)
        self.osa_connected = True
        self.refresh_global_detector_status()
        if output is not None:
            self.osa_output_var.set(str(output))
            self.osa_switch_status_var.set(
                f"OSA routed to output {output} (fiber {fiber_number(output)}) via JDSU channel "
                f"{self.osa_output_switch.channel_for(output)}; spectrum acquired."
            )
        self.show_spectrum(*data, name=None if output is None else self.osa_trace_name(output),
                           output_port=output)
        self.finish_activity("osa_read", "OSA trace read complete")

    def read_selected_osa_output(self):
        self.start_osa_read(self.osa_switch_output_var.get())

    def read_all_osa_outputs(self):
        try:
            read = self.osa_reader()
            self.require_osa_lasers()
            self.require_jdsu()
            outputs = self.osa_output_switch.mapped_outputs()
            if not outputs:
                raise RuntimeError("Map at least one output fiber to a JDSU channel in Selector setup")
        except (RuntimeError, ValueError) as error:
            messagebox.showerror("OSA read unavailable", str(error), parent=self)
            return
        self.set_osa_reading(True)
        self.claim_osa_lasers(True)
        self.begin_activity("osa_read", "Reading all OSA outputs...", len(outputs) + 1)
        self.osa_switch_status_var.set(f"Reading OSA spectra from outputs {', '.join(map(str, outputs))}...")

        def acquire_all():
            spectra = []
            lasers_started = False
            try:
                self.light_osa_lasers()
                lasers_started = True
                for output in outputs:
                    self.osa_output_switch.select_output(output)
                    spectrum = read(output)
                    spectra.append((output, spectrum))
                    self.after(0, lambda o=output, i=len(spectra): self.update_activity(
                        "osa_read", i, detail=f"OSA output {o} read ({i}/{len(outputs)})"))
            except Exception as error:
                self.after(0, lambda error=error: self.osa_failed(str(error)))
            else:
                self.after(0, lambda: self.show_all_osa_spectra(spectra))
            finally:
                if lasers_started:
                    try:
                        self.finish_osa_lasers()
                    except Exception:
                        pass

        threading.Thread(target=acquire_all, daemon=True).start()

    def show_all_osa_spectra(self, spectra):
        self.set_osa_reading(False)
        self.claim_osa_lasers(False)
        # Each "Read all" sweep gets its own figure, with every output overlaid in it.
        opened = False
        for output, (wave, power) in spectra:
            opened = self.show_spectrum(wave, power, name=self.osa_trace_name(output), restore_buttons=False,
                                        output_port=output, new_window=not opened) or opened
        if spectra:
            self.osa_output_var.set(str(spectra[-1][0]))
        self.osa_switch_status_var.set(f"Read {len(spectra)} OSA output spectra; export them from the plot window.")
        self.finish_activity("osa_read", f"Read {len(spectra)} OSA outputs")

    def read_spectrum(self):
        """Read the currently connected OSA without changing the output selector."""
        self.start_osa_read()

    def start_osa_live(self):
        """Record every completed OSA spectrum to CSV and overlay recent traces."""
        if self.measurement_busy() or self.osa_button.instate(["disabled"]):
            messagebox.showerror("OSA busy", "Wait for the current measurement to finish", parent=self)
            return
        try:
            host, port = self.osa_connection()
            self.require_osa_lasers()
            self.require_jdsu()
            output = int(self.osa_switch_output_var.get())
            self.osa_output_switch.channel_for(output)
        except ValueError as error:
            messagebox.showerror("OSA recording", str(error), parent=self)
            return
        except RuntimeError as error:
            messagebox.showerror("OSA recording", str(error), parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self, title="Save live OSA spectra", defaultextension=".csv",
            filetypes=[("CSV data", "*.csv")], initialfile=f"osa_live_{datetime.now():%Y%m%d_%H%M%S}.csv")
        if not path:
            return
        stop = threading.Event()
        self.osa_live_stop = stop
        self._osa_live_output = output
        self.set_osa_reading(True)
        self.claim_osa_lasers(True)
        self.osa_live_stop_button.configure(state="normal")
        self.begin_activity("osa_read", "Recording OSA spectra...")

        def acquire():
            count = 0
            error_message = None
            lasers_started = False
            try:
                self.light_osa_lasers()
                lasers_started = True
                self.osa_output_switch.select_output(output)
                with open(path, "w", newline="", encoding="utf-8") as file:
                    writer = csv.writer(file)
                    writer.writerow(("trace", "completed_at", "wavelength_nm", "power_dbm"))
                    file.flush()
                    while not stop.is_set():
                        # After the first fresh read, each call waits for one new sweep.
                        wave, power = osa.get_spectrum(host, port, fresh_sweeps=2 if count == 0 else 1)
                        wave, power = osa.trim_spurious_tail(wave, power)
                        completed_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
                        count += 1
                        writer.writerows((count, completed_at, x, y) for x, y in zip(wave, power))
                        file.flush()
                        self.after(0, lambda w=wave, p=power, n=count, t=completed_at:
                                   self.show_osa_live_trace(w, p, n, t))
            except Exception as error:
                error_message = str(error) or type(error).__name__
            finally:
                if lasers_started:
                    try:
                        self.finish_osa_lasers()
                    except Exception as error:
                        error_message = error_message or str(error)
            self.after(0, lambda n=count, message=error_message: self.finish_osa_live(n, path, message))

        threading.Thread(target=acquire, daemon=True).start()

    def stop_osa_live(self):
        if self.osa_live_stop is not None:
            self.osa_live_stop.set()
            self.osa_live_stop_button.configure(state="disabled")
            self.osa_settings_status_var.set("Stopping after the current OSA read...")

    def show_osa_live_trace(self, wave, power, number, completed_at):
        if self.osa_live_stop is None:
            return
        self.show_spectrum(wave, power, name=f"{number} · {completed_at[11:23]}",
                           restore_buttons=False, new_window=number == 1, trimmed=True,
                           output_port=self._osa_live_output)
        axes = self.osa_axes
        if axes is not None:
            while len(axes.lines) > 20:
                axes.lines[0].remove()
            axes.legend(loc="best")
            axes.figure.canvas.draw_idle()
        self.osa_settings_status_var.set(f"Recording OSA trace {number}; peak {max(power):.2f} dBm")

    def finish_osa_live(self, count, path, error):
        self.osa_live_stop = None
        self.osa_live_stop_button.configure(state="disabled")
        self.set_osa_reading(False)
        self.claim_osa_lasers(False)
        self.osa_connected = error is None
        self.refresh_global_detector_status()
        self.finish_activity("osa_read", f"Recorded {count} OSA traces")
        self.osa_settings_status_var.set(f"Recorded {count} OSA traces to {path}" +
                                         (f"; stopped with error: {error}" if error else ""))
        if error:
            messagebox.showerror("OSA recording stopped", error, parent=self)

    def osa_failed(self, error):
        self.finish_activity("osa_read", "OSA read failed")
        self.set_osa_reading(False)
        self.claim_osa_lasers(False)
        self.osa_switch_status_var.set(f"OSA read failed: {error}")
        self.osa_connected = False
        self.refresh_global_detector_status()
        messagebox.showerror("OSA read failed", error, parent=self)

    def show_spectrum(self, wave, power, name=None, restore_buttons=True, output_port=None, trimmed=False,
                      markers=(), new_window=None):
        """Plot an OSA trace; ``markers`` are (wavelength nm, colour, label) drawn as vertical lines.

        ``new_window`` forces (True) or suppresses (False) a new plot window; None follows the plot mode.
        Returns True when the trace was plotted.
        """
        if restore_buttons:
            self.set_osa_reading(False)
        try:
            if not trimmed:
                wave, power = osa.trim_spurious_tail(wave, power)
        except ValueError as error:
            messagebox.showerror("OSA trace unavailable", str(error), parent=self)
            return
        self.trace_count += 1
        try:
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
            from matplotlib.figure import Figure
        except ImportError:
            messagebox.showerror("Plot unavailable", "Install matplotlib to plot OSA traces:\npython -m pip install matplotlib", parent=self)
            return
        if name is None:
            name = simpledialog.askstring("Trace name", "Name for this OSA trace:", initialvalue=f"Trace {self.trace_count}", parent=self)
            if name is None:
                return
        name = name.strip() or f"Trace {self.trace_count}"
        if output_port is None:
            selected_output = self.detector_port(self.osa_output_var)
            output_port = None if selected_output is None else selected_output + 1
        if hasattr(self, "record_osa_sampled_powers"):
            self.record_osa_sampled_powers(wave, power, output_port)
        # Dataset saves use the current acquisition for each output, not every
        # historical overlay trace that happens to share the same port.
        if output_port is not None:
            self.osa_trace_records = [item for item in self.osa_trace_records
                                      if item["output_port"] != output_port]
        self.osa_trace_records.append({
            "name": name, "wave": list(wave), "power": list(power), "output_port": output_port,
        })
        if new_window is None:
            new_window = self.osa_plot_mode.get() == "New window"
        new_window = new_window or self.osa_axes is None
        if not new_window:
            try:
                new_window = not self.osa_axes.figure.canvas.get_tk_widget().winfo_exists()
            except tk.TclError:
                new_window = True
        if new_window:
            window = tk.Toplevel(self)
            window.title("OSA Spectrum")
            self.fit_dialog_to_screen(window, preferred_width=900, preferred_height=650)
            figure = Figure(figsize=(8, 5))
            self.osa_axes = figure.add_subplot(xlabel="Wavelength [nm]", ylabel="Power [dBm]", title="OSA Spectrum")
            self.osa_axes.grid(True)
            canvas = FigureCanvasTkAgg(figure, master=window)
            NavigationToolbar2Tk(canvas, window).update()
            ttk.Button(window, text="Export displayed datasets", command=lambda axes=self.osa_axes: self.export_spectra(axes)).pack(anchor="e", padx=8, pady=4)
            canvas.get_tk_widget().configure(**PLOT_MIN_SIZE)
            canvas.get_tk_widget().pack(fill="both", expand=True)
        self.osa_axes.plot(wave, power, linewidth=1.2, label=name)
        # Overlaid traces share their comb lines, so draw each marker once per plot.
        drawn = {line.get_xdata()[0] for line in self.osa_axes.lines if line.get_gid() == WDM_MARKER_GID}
        for wavelength, color, label in markers:
            if wavelength in drawn:
                continue
            drawn.add(wavelength)
            self.osa_axes.axvline(wavelength, color=color, linestyle="--", linewidth=1, gid=WDM_MARKER_GID,
                                  label="_nolegend_")
            self.osa_axes.text(wavelength, 0.98, label, color=color, fontsize=8, rotation=90, ha="right", va="top",
                               transform=self.osa_axes.get_xaxis_transform())
        self.osa_axes.legend(loc="best")
        self.osa_axes.figure.canvas.draw_idle()
        return True

    def export_spectra(self, axes):
        parent = axes.figure.canvas.get_tk_widget().winfo_toplevel()
        traces = [(line.get_label(), list(line.get_xdata()), list(line.get_ydata())) for line in axes.lines
                  if line.get_visible() and line.get_gid() != WDM_MARKER_GID]
        if not traces:
            messagebox.showinfo("Export datasets", "There are no displayed traces to export.", parent=parent)
            return
        path = filedialog.asksaveasfilename(parent=parent, title="Export displayed datasets", defaultextension=".csv", filetypes=[("CSV data", "*.csv")], initialfile=f"osa_spectra_{datetime.now():%Y%m%d_%H%M%S}.csv")
        if not path:
            return
        description = simpledialog.askstring("Dataset description", "Short description (optional):", parent=parent)
        if description is None:
            return
        try:
            write_spectra(path, traces, description)
        except (OSError, ValueError) as error:
            messagebox.showerror("Export failed", str(error), parent=parent)
            return
        messagebox.showinfo("Export complete", f"Saved {len(traces)} trace(s) to:\n{path}", parent=parent)
